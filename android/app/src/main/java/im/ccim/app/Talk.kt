package im.ccim.app

import android.Manifest
import android.annotation.SuppressLint
import android.content.pm.PackageManager
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import androidx.core.content.ContextCompat
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.io.ByteArrayOutputStream
import java.io.InputStream
import java.util.UUID
import kotlin.math.sqrt

/** 麦克风：16kHz 单声道 16 位，每 0.1 秒交出一块和它的音量（0～1）。 */
class Mic(private val onData: (ByteArray, Int, Float) -> Unit) {
    private var rec: AudioRecord? = null
    private var fake: InputStream? = null
    @Volatile private var running = false
    private var thread: Thread? = null

    @SuppressLint("MissingPermission")
    fun start(): Boolean {
        if (running || !granted()) return false
        fake = FakeMic.open()
        if (fake == null) {
            val min = AudioRecord.getMinBufferSize(RATE, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT)
            val r = runCatching {
                AudioRecord(MediaRecorder.AudioSource.VOICE_RECOGNITION, RATE, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT, maxOf(min, RATE))
            }.getOrNull() ?: return false
            if (r.state != AudioRecord.STATE_INITIALIZED) { r.release(); return false }
            r.startRecording()
            if (r.recordingState != AudioRecord.RECORDSTATE_RECORDING) { r.release(); return false }   // 正在打电话等，麦克风被占着
            rec = r
        }
        running = true
        thread = Thread {
            val buf = ByteArray(RATE * 2 / 10)
            while (running) {
                val n = rec?.read(buf, 0, buf.size) ?: fakeRead(buf)
                if (n > 0) onData(buf, n, level(buf, n)) else if (n < 0) break
            }
        }.apply { start() }
        return true
    }

    private fun fakeRead(buf: ByteArray): Int {
        Thread.sleep(100)
        val n = fake?.read(buf) ?: -1
        if (n > 0) return n
        buf.fill(0)                       // 读完了接着给静音，和真麦克风一样
        return buf.size
    }

    fun stop() {
        if (!running) return
        running = false
        runCatching { rec?.stop() }       // 让卡在 read 里的线程马上回来
        thread?.join(500)
        rec?.release(); rec = null
        fake?.close(); fake = null
    }

    private fun level(b: ByteArray, n: Int): Float {
        var sum = 0.0
        var i = 0
        while (i + 1 < n) {
            val v = ((b[i + 1].toInt() shl 8) or (b[i].toInt() and 0xff)) / 32768.0
            sum += v * v
            i += 8
        }
        return minOf(1.0, sqrt(sum / maxOf(1, n / 8)) * 7).toFloat()
    }

    companion object {
        const val RATE = 16000
        fun granted() = ContextCompat.checkSelfPermission(App.ctx, Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED
    }
}

/** 一次录音：边录边传给电脑识别（/api/voice/chunk），说的同时出字。传的中途断过就在最后把整段重来一遍，录音一直留着。 */
class Take(private val machine: String?) {
    val text = MutableStateFlow("")
    val levels = MutableStateFlow(emptyList<Float>())
    val note = MutableStateFlow<String?>(null)
    val startedAt = System.currentTimeMillis()

    private val sid = UUID.randomUUID().toString().replace("-", "").take(16)
    private val pcm = ByteArrayOutputStream()
    private val mic = Mic { b, n, lv ->
        synchronized(pcm) { pcm.write(b, 0, n) }
        levels.value = (levels.value + lv).takeLast(64)
    }
    private var job: Job? = null
    private var sent = 0
    private var seq = 0
    private var raw = ""
    private var bad = false
    @Volatile private var stopping = false

    fun start(): Boolean {
        if (!mic.start()) return false
        job = Store.scope.launch(Dispatchers.IO) {
            runCatching { Api.post("/api/voice/prepare", machine = machine) }
            while (isActive && !stopping) {
                if (size() - sent < Mic.RATE * 2) { delay(100); continue }     // 攒够 1 秒传一块
                try {
                    push(false)
                } catch (e: CancellationException) {
                    throw e
                } catch (e: Exception) {
                    note.value = "网络不好，先录着"
                    bad = true                                                 // 电脑那边可能收到了也可能没有：最后整段重来
                    delay(1000)
                }
            }
        }
        return true
    }

    private fun size() = synchronized(pcm) { pcm.size() }
    private fun all() = synchronized(pcm) { pcm.toByteArray() }

    private suspend fun push(final: Boolean) {
        val data = all()
        val end = data.size / 2 * 2
        val part = data.copyOfRange(sent, end)
        var r = Api.voiceChunk(sid, seq, final, part, machine)
        var tries = 0
        while (final && r.has("preparing")) {
            note.value = r.o("preparing").s("text") ?: "正在准备语音识别"
            if (++tries > 30) throw ApiError(0, "语音识别还没准备好，过一会儿再试。")
            r = Api.voiceChunk(sid, seq, true, part, machine)                  // 同一块重发，电脑不会重复收
        }
        sent = end
        seq++
        if (r.has("preparing")) { note.value = r.o("preparing").s("text"); return }   // 先存着，后面的块一起补上
        note.value = null
        if (r.b("lost")) bad = true
        raw = join(raw, r.s("text") ?: "")
        text.value = join(raw, r.s("partial") ?: "")
    }

    /** 说完了：停下录音，等最后一段识别完。没说话返回空。 */
    suspend fun finish(): String = withContext(Dispatchers.IO) {
        stop()
        job?.join()
        if (size() < Mic.RATE * 2 * 4 / 10) return@withContext ""
        if (!bad) try { push(true); return@withContext raw } catch (e: CancellationException) { throw e } catch (e: Exception) { bad = true }
        again()
    }

    private suspend fun again(): String {
        repeat(15) {
            val r = Api.transcribe(all(), machine)                            // 没准备好时它自己会等几秒
            if (!r.has("preparing")) { note.value = null; return (r.s("text") ?: "").also { raw = it; text.value = it } }
            note.value = r.o("preparing").s("text") ?: "正在准备语音识别"
        }
        throw ApiError(0, "语音识别还没准备好，过一会儿再试。")
    }

    fun stop() { stopping = true; mic.stop() }

    fun drop() { stop(); job?.cancel() }

    private fun join(a: String, b: String) =
        if (a.isNotEmpty() && b.isNotEmpty() && a.last().isAscii() && b.first().isAscii()) "$a $b" else a + b

    private fun Char.isAscii() = code < 128 && isLetterOrDigit()
}

/** 说给谁：总台，或者某个对话。 */
data class TalkTo(val desk: Boolean, val chat: String?, val name: String, val avatar: String?, val machine: String?)

enum class TalkStep { Rec, Finish, Hold, Failed }

data class TalkState(
    val to: TalkTo,
    val step: TalkStep,
    val locked: Boolean = false,        // 不用一直按着
    val cancelling: Boolean = false,
    val text: String = "",
    val until: Long = 0,                // 到这个时间就发出去，之前能撤回
    val error: String? = null,
)

/** 按住说话（#1138）：录音 → 识别 → 留几秒可以撤回 → 发出去。整个 App 同一时间只有一段。 */
object Talk {
    const val HOLD = 3000L
    private const val MAX = 10 * 60_000L

    val state = MutableStateFlow<TalkState?>(null)
    /** 撤回的、没能直接发的文字：放进那个对话的输入框里接着改。 */
    val draft = MutableStateFlow<Pair<String, String>?>(null)
    var take: Take? = null
        private set
    private var job: Job? = null

    private fun set(f: (TalkState) -> TalkState) { state.value = state.value?.let(f) }

    fun begin(to: TalkTo): Boolean {
        if (state.value?.step == TalkStep.Hold) sendNow()                     // 上一句还在等撤回：不等了，直接发
        if (state.value != null && state.value?.step != TalkStep.Failed) return false
        val t = Take(to.machine)
        if (!t.start()) { Store.toast.tryEmit("打不开麦克风，可能别的应用正在用"); return false }
        if (to.desk) Desk.warm(to.machine)
        job?.cancel()
        take = t
        state.value = TalkState(to, TalkStep.Rec)
        job = Store.scope.launch {
            delay(MAX)
            if (state.value?.step == TalkStep.Rec) { Store.toast.tryEmit("一次最多说 10 分钟"); finish() }
        }
        return true
    }

    fun lock() = set { if (it.step == TalkStep.Rec) it.copy(locked = true, cancelling = false) else it }
    fun aim(cancel: Boolean) = set { if (it.step == TalkStep.Rec && it.cancelling != cancel) it.copy(cancelling = cancel) else it }

    fun cancel() {
        job?.cancel()
        take?.drop(); take = null
        state.value = null
    }

    /** 说完了，识别最后一段。draftOnly：不直接发，放进输入框（说到一半被打断时）。 */
    fun finish(draftOnly: Boolean = false) {
        val s = state.value ?: return
        val t = take ?: return
        if (s.step != TalkStep.Rec && s.step != TalkStep.Failed) return
        job?.cancel()
        state.value = s.copy(step = TalkStep.Finish, cancelling = false, error = null)
        job = Store.scope.launch {
            val text = try {
                t.finish().trim()
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                state.value = s.copy(step = TalkStep.Failed, text = "", error = e.message?.takeIf { e is ApiError } ?: "网络不好，没转成文字")
                return@launch
            }
            take = null
            if (text.isBlank()) {
                state.value = null
                Store.toast.tryEmit("没听清，再说一次")
            } else if (draftOnly) {
                toDraft(s.to, text)
            } else hold(s.to, text)
        }
    }

    private fun hold(to: TalkTo, text: String) {
        state.value = TalkState(to, TalkStep.Hold, text = text, until = System.currentTimeMillis() + HOLD)
        job = Store.scope.launch {
            delay(HOLD)
            send(to, text)
        }
    }

    fun sendNow() {
        val s = state.value ?: return
        if (s.step != TalkStep.Hold) return
        job?.cancel()
        job = Store.scope.launch { send(s.to, s.text) }
    }

    private suspend fun send(to: TalkTo, text: String) {
        state.value = null
        try {
            if (to.desk) Desk.say(text, to.machine) else Store.send(to.chat!!, text, emptyList(), to.machine, voice = true)
        } catch (e: CancellationException) {
            throw e
        } catch (e: Exception) {
            if (state.value == null) state.value = TalkState(to, TalkStep.Failed, text = text, error = e.message?.takeIf { e is ApiError } ?: "网络不好，没发出去")
            else toDraft(to, text, open = false)                              // 已经在说下一句了：这句放回输入框，不丢
        }
    }

    fun retry() {
        val s = state.value ?: return
        if (s.step != TalkStep.Failed) return
        if (s.text.isBlank()) finish() else { job?.cancel(); job = Store.scope.launch { send(s.to, s.text) } }
    }

    /** 撤回：文字放进输入框，改完自己发。 */
    fun withdraw() {
        val s = state.value ?: return
        if (s.text.isBlank()) return cancel()
        job?.cancel()
        toDraft(s.to, s.text)
    }

    private fun toDraft(to: TalkTo, text: String, open: Boolean = true) {
        if (open) state.value = null
        Store.scope.launch {
            val id = to.chat ?: runCatching { Desk.ensure(to.machine) }.getOrNull()
            if (id == null) {
                state.value = TalkState(to, TalkStep.Failed, text = text, error = "连不上总台")
                return@launch
            }
            draft.value = id to text
            if (open && Store.open.value?.id != id) Store.openChat(id, to.machine)
        }
    }

    /** App 切到后台：正在说的先停下放进输入框，不替用户把半句话发出去；已经说完在等撤回的直接发。 */
    fun background() {
        when (state.value?.step) {
            TalkStep.Rec -> finish(draftOnly = true)
            TalkStep.Hold -> sendNow()
            else -> {}
        }
    }
}
