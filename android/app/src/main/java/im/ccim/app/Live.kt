package im.ccim.app

import android.app.Application
import coil3.ImageLoader
import im.ccim.app.phone.Peer
import im.ccim.app.phone.PhoneLog
import coil3.SingletonImageLoader
import coil3.network.okhttp.OkHttpNetworkFetcherFactory
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import androidx.lifecycle.DefaultLifecycleObserver
import androidx.lifecycle.LifecycleOwner
import androidx.lifecycle.ProcessLifecycleOwner
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.launch
import kotlinx.serialization.json.jsonObject
import okhttp3.Request
import okhttp3.Response
import okhttp3.sse.EventSource
import okhttp3.sse.EventSourceListener
import okhttp3.sse.EventSources

class App : Application() {
    override fun onCreate() {
        super.onCreate()
        ctx = this
        Api.init(this)
        Store.init(this)
        Notifier.init(this)
        PhoneLog.load()
        Peer.init()
        SingletonImageLoader.setSafe { c ->
            ImageLoader.Builder(c).components { add(OkHttpNetworkFetcherFactory(callFactory = { Api.http })) }.build()
        }
        ProcessLifecycleOwner.get().lifecycle.addObserver(object : DefaultLifecycleObserver {
            override fun onStart(owner: LifecycleOwner) {
                foreground = true
                if (Store.signedIn.value) { Live.start(); Store.refresh() }
            }
            override fun onStop(owner: LifecycleOwner) { foreground = false; Talk.background() }
        })
    }

    companion object {
        lateinit var ctx: Context
        @Volatile var foreground = false
    }
}

/** 一条推送连接（/api/events）：App 开着时、后台连接开着时都靠它收新消息。 */
object Live {
    val connected = MutableStateFlow(false)
    private var source: EventSource? = null
    private var retry: Job? = null
    private var wanted = false
    private var fails = 0

    @Synchronized
    fun start() {
        wanted = true
        if (source != null || retry?.isActive == true) return
        connect()
    }

    @Synchronized
    fun stop() {
        wanted = false
        retry?.cancel(); retry = null
        source?.cancel(); source = null
        connected.value = false
    }

    @Synchronized
    private fun connect() {
        if (!wanted || !Api.loggedIn) return
        val req = Request.Builder().url(Api.url("/api/events")).header("Accept", "text/event-stream").build()
        source = EventSources.createFactory(Api.stream).newEventSource(req, object : EventSourceListener() {
            override fun onOpen(eventSource: EventSource, response: Response) {
                val again = fails > 0 || connected.value
                fails = 0
                connected.value = true
                if (again) Store.scope.launch { Store.refresh() }   // 断开的这段时间可能漏了消息
            }

            override fun onEvent(eventSource: EventSource, id: String?, type: String?, data: String) {
                val ev = runCatching { JSON.parseToJsonElement(data).jsonObject }.getOrNull() ?: return
                Store.scope.launch { Store.apply(ev); Notifier.onEvent(ev) }
            }

            override fun onClosed(eventSource: EventSource) = again(eventSource, null)

            override fun onFailure(eventSource: EventSource, t: Throwable?, response: Response?) =
                again(eventSource, response?.code)
        })
    }

    @Synchronized
    private fun again(es: EventSource, code: Int?) {
        if (source !== es) return
        source = null
        connected.value = false
        if (code == 401) { Store.refresh(); }   // 先用记住的设备换一次登录
        fails++
        val wait = minOf(60_000L, 1000L shl minOf(fails, 6))
        retry = Store.scope.launch { delay(wait); synchronized(this@Live) { retry = null; connect() } }
    }
}

class BootReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        if (LiveService.needed()) LiveService.start(context)
    }
}
