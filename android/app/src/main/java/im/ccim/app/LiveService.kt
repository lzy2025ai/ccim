package im.ccim.app

import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import androidx.core.app.ServiceCompat
import im.ccim.app.phone.Peer
import androidx.core.content.ContextCompat
import kotlinx.coroutines.Job
import kotlinx.coroutines.flow.collectLatest
import kotlinx.coroutines.launch

/** 后台保持推送连接：App 不在前台时也能收到回答完成、等你审批的通知；手机接入了总控时也靠它常驻（#1086）。 */
class LiveService : Service() {
    private var watch: Job? = null

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == STOP || !needed()) {
            stopSelf()
            return START_NOT_STICKY
        }
        val type = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) ServiceInfo.FOREGROUND_SERVICE_TYPE_REMOTE_MESSAGING else 0
        runCatching { ServiceCompat.startForeground(this, Notifier.LIVE_ID, Notifier.live(this, Live.connected.value), type) }
            .onFailure { stopSelf(); return START_NOT_STICKY }
        if (Api.loggedIn && Prefs.background) Live.start()
        if (Peer.paired) Peer.start()
        if (watch == null) {
            watch = Store.scope.launch {
                Live.connected.collectLatest { Notifier.updateLive(this@LiveService, it) }
            }
        }
        return START_STICKY
    }

    override fun onDestroy() {
        watch?.cancel()
        if (!App.foreground) Live.stop()
        super.onDestroy()
    }

    companion object {
        private const val STOP = "stop"

        fun start(ctx: Context) {
            runCatching { ContextCompat.startForegroundService(ctx, Intent(ctx, LiveService::class.java)) }
        }

        fun stop(ctx: Context) {
            if (Peer.paired) {                 // 手机接入着：服务还要留着跑，只断开收通知的连接
                if (!App.foreground) Live.stop()
                return
            }
            runCatching { ctx.startService(Intent(ctx, LiveService::class.java).setAction(STOP)) }
        }

        /** 要不要常驻：开了后台通知，或者这台手机接入了总控。 */
        fun needed(): Boolean = (Api.loggedIn && Prefs.background) || Peer.paired

        /** 接入开关变了：按现在要不要常驻启动或停掉。 */
        fun refresh(ctx: Context) {
            if (needed()) start(ctx)
            else runCatching { ctx.startService(Intent(ctx, LiveService::class.java).setAction(STOP)) }
        }
    }
}
