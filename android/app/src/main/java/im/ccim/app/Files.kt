package im.ccim.app

import android.Manifest
import android.annotation.SuppressLint
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import android.net.Uri
import android.provider.OpenableColumns
import android.webkit.MimeTypeMap
import androidx.core.content.ContextCompat
import androidx.core.content.FileProvider
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.withContext
import kotlinx.serialization.json.JsonObject
import java.io.ByteArrayOutputStream
import java.io.File

object Files {
    data class Info(val name: String, val size: Long)

    fun info(ctx: Context, uri: Uri): Info {
        var name: String? = null
        var size = -1L
        runCatching {
            ctx.contentResolver.query(uri, arrayOf(OpenableColumns.DISPLAY_NAME, OpenableColumns.SIZE), null, null, null)?.use { c ->
                if (c.moveToFirst()) {
                    name = c.getString(0)
                    if (!c.isNull(1)) size = c.getLong(1)
                }
            }
        }
        if (name.isNullOrBlank()) {
            val ext = MimeTypeMap.getSingleton().getExtensionFromMimeType(ctx.contentResolver.getType(uri) ?: "") ?: "bin"
            name = "文件-${System.currentTimeMillis() / 1000}.$ext"
        }
        if (size < 0) size = runCatching { ctx.contentResolver.openAssetFileDescriptor(uri, "r")?.use { it.length } }.getOrNull() ?: -1L
        return Info(name!!, size)
    }

    /** 传到电脑上，返回发消息时带的 files 里的一项。 */
    suspend fun upload(ctx: Context, uri: Uri, machine: String?): JsonObject = withContext(Dispatchers.IO) {
        val i = info(ctx, uri)
        val bytes = if (i.size < 0) ctx.contentResolver.openInputStream(uri)!!.use { it.readBytes() } else null
        Api.upload(i.name, bytes?.size?.toLong() ?: i.size, { bytes?.inputStream() ?: ctx.contentResolver.openInputStream(uri)!! }, machine)
    }

    fun isImage(name: String) = name.substringAfterLast('.', "").lowercase() in setOf("png", "jpg", "jpeg", "gif", "webp", "heic", "bmp")

    /** 取到手机上（走 HTTP 缓存，没变过的不重新下载）。progress(已收, 总数)，总数不知道时是 -1。 */
    suspend fun fetch(ctx: Context, chat: String, path: String, name: String, machine: String?, progress: (Long, Long) -> Unit = { _, _ -> }): File =
        withContext(Dispatchers.IO) {
            val dir = File(ctx.cacheDir, "files").apply { mkdirs() }
            val out = File(dir, name.replace('/', '_'))
            val tmp = File(dir, out.name + ".part")
            Api.download(chat, path, machine).use { r ->
                if (!r.isSuccessful) throw ApiError(r.code, "文件取不到了")
                val body = r.body!!
                val total = body.contentLength()
                tmp.outputStream().use { o ->
                    val input = body.byteStream()
                    val buf = ByteArray(64 shl 10)
                    var got = 0L
                    var last = 0L
                    while (true) {
                        val n = input.read(buf)
                        if (n < 0) break
                        o.write(buf, 0, n)
                        got += n
                        val now = System.currentTimeMillis()
                        if (now - last > 150) { last = now; withContext(Dispatchers.Main) { progress(got, total) } }
                    }
                }
            }
            tmp.renameTo(out)
            out
        }

    /** 存到相册（Pictures/ccim）。 */
    suspend fun saveImage(ctx: Context, chat: String, path: String, name: String, machine: String?) {
        if (android.os.Build.VERSION.SDK_INT < 29) throw ApiError(0, "这台手机的系统版本太旧，存不了")
        val f = fetch(ctx, chat, path, name, machine)
        withContext(Dispatchers.IO) {
            val values = android.content.ContentValues().apply {
                put(android.provider.MediaStore.Images.Media.DISPLAY_NAME, name)
                put(android.provider.MediaStore.Images.Media.MIME_TYPE,
                    MimeTypeMap.getSingleton().getMimeTypeFromExtension(f.extension.lowercase()) ?: "image/png")
                put(android.provider.MediaStore.Images.Media.RELATIVE_PATH, "Pictures/ccim")
            }
            val uri = ctx.contentResolver.insert(android.provider.MediaStore.Images.Media.EXTERNAL_CONTENT_URI, values)
                ?: throw ApiError(0, "没存成")
            ctx.contentResolver.openOutputStream(uri)!!.use { o -> f.inputStream().use { it.copyTo(o) } }
        }
    }

    /** 下载对话里的文件，用手机上能打开它的 App 打开。 */
    suspend fun open(ctx: Context, chat: String, path: String, name: String, machine: String?, progress: (Long, Long) -> Unit = { _, _ -> }) {
        val f = fetch(ctx, chat, path, name, machine, progress)
        val uri = FileProvider.getUriForFile(ctx, ctx.packageName + ".files", f)
        val type = MimeTypeMap.getSingleton().getMimeTypeFromExtension(f.extension.lowercase()) ?: "*/*"
        val view = Intent(Intent.ACTION_VIEW).setDataAndType(uri, type)
            .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK)
        runCatching { ctx.startActivity(Intent.createChooser(view, name).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)) }
            .onFailure { throw ApiError(0, "手机上没有能打开它的 App") }
    }

    fun size(n: Long): String = when {
        n < 1024 -> "$n B"
        n < 1024 * 1024 -> "%.0f KB".format(n / 1024.0)
        else -> "%.1f MB".format(n / 1024.0 / 1024.0)
    }
}

/** 按住说话：录 16kHz 单声道 16 位裸 PCM，松开后交给电脑转成文字（和网页的语音输入同一个接口）。 */
class Voice(private val ctx: Context) {
    private var rec: AudioRecord? = null
    private var buf = ByteArrayOutputStream()
    @Volatile private var running = false
    private var thread: Thread? = null

    fun granted() = ContextCompat.checkSelfPermission(ctx, Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED

    @SuppressLint("MissingPermission")
    fun start(): Boolean {
        if (!granted() || running) return false
        val min = AudioRecord.getMinBufferSize(RATE, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT)
        val r = runCatching {
            AudioRecord(MediaRecorder.AudioSource.VOICE_RECOGNITION, RATE, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT, maxOf(min, RATE))
        }.getOrNull() ?: return false
        if (r.state != AudioRecord.STATE_INITIALIZED) { r.release(); return false }
        buf = ByteArrayOutputStream()
        rec = r
        running = true
        r.startRecording()
        thread = Thread {
            val chunk = ByteArray(3200)
            while (running) {
                val n = r.read(chunk, 0, chunk.size)
                if (n > 0) synchronized(buf) { buf.write(chunk, 0, n) }
            }
        }.apply { start() }
        return true
    }

    /** 停下，返回录到的声音；cancel 时丢掉。 */
    fun stop(cancel: Boolean = false): ByteArray? {
        if (!running) return null
        running = false
        thread?.join(500)
        rec?.runCatching { stop(); release() }
        rec = null
        val data = synchronized(buf) { buf.toByteArray() }
        return if (cancel || data.size < RATE * 2 * 4 / 10) null else data   // 不到 0.4 秒当没说
    }

    companion object {
        const val RATE = 16000

        /** 转成文字，再整理成通顺的书面文字；整理失败用原话。 */
        suspend fun toText(pcm: ByteArray, machine: String?): String = withContext(Dispatchers.IO) {
            var raw = ""
            repeat(30) {
                val r = Api.transcribe(pcm, machine)
                if (r.has("preparing")) { delay(2000); return@repeat }
                raw = r.s("text") ?: ""
                return@withContext polish(raw, machine)
            }
            raw
        }

        private suspend fun polish(raw: String, machine: String?): String {
            if (raw.length < 6) return raw
            return runCatching { Api.post("/api/voice/polish", jobj("text" to raw, "context" to "", "light" to true), machine).s("text") }
                .getOrNull()?.takeIf { it.isNotBlank() } ?: raw
        }
    }
}
