package im.ccim.app

import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.provider.Settings
import androidx.core.content.FileProvider
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import okhttp3.Request
import java.io.File
import java.io.FileOutputStream
import java.security.MessageDigest

/** 服务器上的新版本（#1090）：查版本、下载、校验，交给系统安装器覆盖安装。 */
object Updater {
    data class Release(val code: Int, val name: String, val notes: String, val size: Long, val sha256: String)

    sealed interface Phase {
        data object Idle : Phase
        data object Checking : Phase
        data class Downloading(val done: Long, val total: Long) : Phase
        data class Ready(val file: File) : Phase
        data class Failed(val message: String) : Phase
    }

    private const val LATEST = "/api/android/latest"
    private const val APK = "/api/android/apk"
    private const val DAY = 24 * 3600 * 1000L

    val current: Int get() = BuildConfig.VERSION_CODE
    val currentName: String get() = BuildConfig.VERSION_NAME

    /** 比手上这个新的版本；没有是 null。 */
    val latest = MutableStateFlow<Release?>(null)
    val phase = MutableStateFlow<Phase>(Phase.Idle)

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main)
    private var job: Job? = null
    private var waitingPermission = false
    private var tell = false          // 用户点了「检查更新」，查完要告诉结果
    private val prefs get() = App.ctx.getSharedPreferences("update", Context.MODE_PRIVATE)
    private val dir get() = File(App.ctx.cacheDir, "files/update")

    /** 打开 App 时：一天最多真去查一次，其余时候用上次查到的。 */
    fun checkDaily() {
        if (latest.value == null) latest.value = cached()?.takeIf { it.code > current }
        if (latest.value == null) dir.listFiles()?.forEach { it.delete() }   // 升级完留下的安装包
        if (System.currentTimeMillis() - prefs.getLong("checked", 0) < DAY) return
        check(manual = false)
    }

    /** 账号面板里点「检查更新」。 */
    fun check(manual: Boolean = true) {
        if (manual) { tell = true; if (latest.value == null) phase.value = Phase.Checking }
        if (job?.isActive == true) return    // 自动检查还没回来：等它回来，结果照样告诉用户
        job = scope.launch {
            val r = runCatching { Api.get(LATEST, quick = true) }
            val manual = tell
            tell = false
            r.onSuccess { o ->
                prefs.edit().putLong("checked", System.currentTimeMillis()).apply()
                val code = o.d("versionCode")?.toInt() ?: 0
                val rel = if (code > 0) Release(code, o.s("versionName") ?: "", o.s("notes") ?: "",
                    o.d("size")?.toLong() ?: 0, o.s("sha256") ?: "") else null
                prefs.edit().putString("latest", rel?.let {
                    jobj("versionCode" to it.code, "versionName" to it.name, "notes" to it.notes, "size" to it.size, "sha256" to it.sha256).toString()
                }).apply()
                latest.value = rel?.takeIf { it.code > current }
                phase.value = readyFile()?.let { Phase.Ready(it) } ?: Phase.Idle
                if (manual && latest.value == null) Store.toast.tryEmit("已是最新版本")
            }.onFailure { e ->
                phase.value = Phase.Idle
                if (manual) Store.toast.tryEmit(when {
                    e is ApiError && e.status == 404 -> "现在查不了更新"
                    e is ApiError -> e.message ?: "没查到，稍后再试"
                    else -> "连不上服务器，稍后再试"
                })
            }
        }
    }

    /** 点「升级」：没下好就下载、校验，下好了交给系统安装。 */
    fun upgrade(ctx: Context) {
        val rel = latest.value ?: return
        readyFile()?.let { return install(ctx, it) }
        if (job?.isActive == true) return
        job = scope.launch {
            phase.value = Phase.Downloading(0, rel.size)
            runCatching { download(rel) }
                .onSuccess { phase.value = Phase.Ready(it); install(ctx, it) }
                .onFailure { phase.value = Phase.Failed(it.message ?: "下载没成功") }
        }
    }

    /** 从系统设置回来：刚开了「允许安装未知应用」就接着装。 */
    fun resumed(ctx: Context) {
        if (!waitingPermission) return
        waitingPermission = false
        val f = readyFile() ?: return
        if (canInstall(ctx)) install(ctx, f)
    }

    private fun cached(): Release? = runCatching {
        val o = JSON.parseToJsonElement(prefs.getString("latest", null) ?: return null).obj()
        Release(o.d("versionCode")!!.toInt(), o.s("versionName") ?: "", o.s("notes") ?: "", o.d("size")?.toLong() ?: 0, o.s("sha256") ?: "")
    }.getOrNull()

    private fun apkOf(rel: Release) = File(dir, "ccim-${rel.code}.apk")

    /** 已经下好、校验过的新版本安装包。 */
    private fun readyFile(): File? {
        val rel = latest.value ?: return null
        return apkOf(rel).takeIf { it.isFile && it.length() == rel.size }
    }

    private suspend fun download(rel: Release): File = withContext(Dispatchers.IO) {
        dir.mkdirs()
        dir.listFiles()?.filter { !it.name.startsWith("ccim-${rel.code}.") }?.forEach { it.delete() }   // 以前版本的
        val part = File(dir, "ccim-${rel.code}.part")
        if (part.length() > rel.size) part.delete()
        val have = part.length()
        val req = Request.Builder().url(Api.url(APK)).header("X-CCIM", "1")
            .apply { if (have > 0) header("Range", "bytes=$have-") }.build()
        Api.http.newCall(req).execute().use { r ->
            if (!r.isSuccessful) throw ApiError(r.code, if (r.code == 404) "这个版本取不到了，重新检查一下" else "下载没成功（${r.code}）")
            val append = r.code == 206
            var done = if (append) have else 0L
            val total = r.body!!.contentLength().let { if (it > 0) it + done else rel.size }
            FileOutputStream(part, append).use { out ->
                val input = r.body!!.byteStream()
                val buf = ByteArray(64 * 1024)
                var last = 0L
                while (true) {
                    val n = input.read(buf)
                    if (n < 0) break
                    out.write(buf, 0, n)
                    done += n
                    val now = System.currentTimeMillis()
                    if (now - last > 150) { last = now; phase.value = Phase.Downloading(done, total) }
                }
            }
        }
        if (rel.sha256.isNotBlank() && sha256(part) != rel.sha256.lowercase()) {
            part.delete()
            throw ApiError(0, "安装包不完整，再点一次重新下载")
        }
        val out = apkOf(rel)
        out.delete()
        if (!part.renameTo(out)) throw ApiError(0, "保存安装包没成功")
        out
    }

    private fun sha256(f: File): String {
        val md = MessageDigest.getInstance("SHA-256")
        f.inputStream().use { i ->
            val buf = ByteArray(64 * 1024)
            while (true) { val n = i.read(buf); if (n < 0) break; md.update(buf, 0, n) }
        }
        return md.digest().joinToString("") { "%02x".format(it) }
    }

    private fun canInstall(ctx: Context) = Build.VERSION.SDK_INT < 26 || ctx.packageManager.canRequestPackageInstalls()

    private fun install(ctx: Context, f: File) {
        if (!canInstall(ctx)) {
            waitingPermission = true
            Store.toast.tryEmit("打开「允许安装应用」后返回")
            runCatching {
                ctx.startActivity(Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, Uri.parse("package:" + ctx.packageName))
                    .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
            }
            return
        }
        val uri = FileProvider.getUriForFile(ctx, ctx.packageName + ".files", f)
        val i = Intent(Intent.ACTION_VIEW).setDataAndType(uri, "application/vnd.android.package-archive")
            .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK)
        runCatching { ctx.startActivity(i) }.onFailure { phase.value = Phase.Failed("打不开系统安装器") }
    }
}
