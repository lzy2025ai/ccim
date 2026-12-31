package im.ccim.app.phone

import android.accessibilityservice.AccessibilityService
import android.app.KeyguardManager
import android.app.usage.StorageStatsManager
import android.content.Intent
import android.content.pm.ApplicationInfo
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Environment
import android.os.PowerManager
import android.os.Process
import android.os.StatFs
import android.os.storage.StorageManager
import android.util.Base64
import im.ccim.app.App
import im.ccim.app.a
import im.ccim.app.b
import im.ccim.app.d
import im.ccim.app.has
import im.ccim.app.s
import im.ccim.app.toJson
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.withContext
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.contentOrNull
import java.io.File

/** 电脑上 Agent 的 phone 工具转来的动作（POST /api/phone/act）。失败抛 Fail，回 400 给 Agent 看原因。 */
object Actions {
    class Fail(msg: String) : Exception(msg)

    private const val PULL_ONE = 20L shl 20
    private const val PULL_ALL = 40L shl 20
    private const val APK_MAX = 100L shl 20

    private val ctx get() = App.ctx
    private val root: File get() = Environment.getExternalStorageDirectory()

    suspend fun run(args: JsonObject): Pair<Int, JsonObject> {
        val action = args.s("action") ?: ""
        val by = args.s("by") ?: args.s("from") ?: "Agent"
        return try {
            val r = withContext(Dispatchers.IO) { act(action, args) }
            PhoneLog.add(by, summary(action, args), true)
            200 to (toJson(r) as JsonObject)
        } catch (e: Fail) {
            PhoneLog.add(by, summary(action, args), false)
            400 to JsonObject(mapOf("error" to JsonPrimitive(e.message ?: "做不了")))
        }
    }

    private fun summary(action: String, a: JsonObject): String = when (action) {
        "status" -> "看手机状态"
        "look" -> "看屏幕"
        "tap" -> "点" + (a.s("text")?.let { "「$it」" } ?: "屏幕")
        "long_press" -> "长按" + (a.s("text")?.let { "「$it」" } ?: "屏幕")
        "swipe" -> "滑动屏幕"
        "type" -> "输入文字"
        "key" -> when (a.s("key")) { "back" -> "返回"; "home" -> "回桌面"; "recents" -> "看最近任务"; else -> "打开通知栏" }
        "open_app" -> "打开 " + (a.s("name") ?: a.s("package") ?: "App")
        "open_url" -> "打开链接"
        "apps" -> "看装了哪些 App"
        "storage" -> "看存储空间"
        "ls" -> "看文件夹 " + (a.s("path") ?: "")
        "big_files" -> "找大文件"
        "delete" -> "删除 ${a.a("paths").size} 个文件"
        "pull" -> "取走 ${a.a("paths").size} 个文件"
        "push" -> "传来 ${a.a("files").size} 个文件"
        "install" -> "安装 " + (a.s("name") ?: "App")
        "uninstall" -> "卸载 " + (a.s("package") ?: "App")
        "notifications" -> "看通知"
        else -> action
    }

    private fun JsonObject.int(k: String): Int? = d(k)?.toInt()
    private fun JsonObject.strs(k: String): List<String> = a(k).mapNotNull { (it as? JsonPrimitive)?.contentOrNull }

    private fun hands(): Hands = Hands.me ?: throw Fail(Perms.need("无障碍"))

    private suspend fun act(action: String, a: JsonObject): Map<String, Any?> = when (action) {
        "status" -> status()
        "look" -> look(a.has("shot").let { !it || a.b("shot") })
        "tap", "long_press" -> tap(a, action == "long_press")
        "swipe" -> swipe(a)
        "type" -> type(a)
        "key" -> key(a.s("key") ?: "")
        "open_app" -> openApp(a)
        "open_url" -> openUrl(a.s("url") ?: throw Fail("没写 url"))
        "apps" -> mapOf("apps" to apps(a.b("system")))
        "storage" -> storage()
        "ls" -> ls(a.s("path") ?: "")
        "big_files" -> bigFiles(a.s("path") ?: "", a.d("min_mb") ?: 50.0, a.int("limit") ?: 50)
        "delete" -> delete(a.strs("paths"))
        "pull" -> pull(a.strs("paths"))
        "push" -> push(a)
        "install" -> Installer.install(a.s("name") ?: "app.apk", a.s("data") ?: throw Fail("没有安装包"), APK_MAX)
        "uninstall" -> Installer.uninstall(a.s("package") ?: throw Fail("没写 package"))
        "notifications" -> notifications(a.s("package"), a.int("limit") ?: 30)
        else -> throw Fail("不认识的动作「$action」")
    }

    // ---------- 状态和屏幕 ----------

    private fun status(): Map<String, Any?> {
        val st = StatFs(root.path)
        return mapOf(
            "name" to Peer.deviceName(), "model" to "${Build.MANUFACTURER} ${Build.MODEL}",
            "android" to Build.VERSION.RELEASE,
            "screen_on" to ctx.getSystemService(PowerManager::class.java).isInteractive,
            "locked" to ctx.getSystemService(KeyguardManager::class.java).isKeyguardLocked,
            "app" to Hands.me?.foreground(),
            "perms" to Perms.all(ctx),
            "storage" to mapOf("total" to st.totalBytes, "free" to st.availableBytes),
            "last_install" to Installer.last,
        ).filterValues { it != null }
    }

    private suspend fun look(shot: Boolean): Map<String, Any?> {
        val h = hands()
        val s = h.scale()
        val (w, hh) = h.screenSize()
        val pkg = h.foreground()
        val locked = ctx.getSystemService(KeyguardManager::class.java).isKeyguardLocked
        val on = ctx.getSystemService(PowerManager::class.java).isInteractive
        val list = h.elements()
        val out = mutableMapOf<String, Any?>(
            "app" to pkg, "label" to pkg?.let { Perms.label(ctx.packageManager, it) },
            "locked" to locked, "screen_on" to on,
            "w" to (w / s).toInt(), "h" to (hh / s).toInt(), "scale" to s,
            "elements" to h.describe(list, s),
        )
        if (!on) out["note"] = "屏幕是黑的，请用户点亮并解锁手机"
        else if (locked) out["note"] = "手机锁着，请用户解锁"
        if (shot && on) {
            val (img, why) = h.shot()
            if (img != null) out["image"] = img else out["note"] = listOfNotNull(out["note"] as? String, why).joinToString("；")
        }
        return out
    }

    private suspend fun tap(a: JsonObject, long: Boolean): Map<String, Any?> {
        val h = hands()
        val s = h.scale()
        val ok = when {
            a.has("i") -> h.tapElem(h.byIndex(a.int("i")!!) ?: throw Fail("没有编号 ${a.int("i")} 的元素，先 look 一次"), long)
            a.has("x") && a.has("y") -> h.tapAt((a.d("x")!! * s).toFloat(), (a.d("y")!! * s).toFloat(), long)
            !a.s("text").isNullOrBlank() -> h.tapElem(h.byText(a.s("text")!!) ?: throw Fail("屏幕上没找到「${a.s("text")}」"), long)
            else -> throw Fail("写 i（look 给的编号）、x 和 y，或者 text")
        }
        if (!ok) throw Fail("没点上，再 look 看一下")
        delay(400)
        return mapOf("ok" to true)
    }

    private suspend fun swipe(a: JsonObject): Map<String, Any?> {
        val h = hands()
        val s = h.scale()
        val (w, hh) = h.screenSize()
        val ms = (a.int("ms") ?: 350).toLong()
        val ok = if (a.has("x1")) {
            h.swipe((a.d("x1")!! * s).toFloat(), (a.d("y1")!! * s).toFloat(), ((a.d("x2") ?: a.d("x1")!!) * s).toFloat(), ((a.d("y2") ?: a.d("y1")!!) * s).toFloat(), ms)
        } else {
            val cx = w / 2f; val cy = hh / 2f; val dx = w * 0.3f; val dy = hh * 0.3f
            when (a.s("dir")) {
                "up" -> h.swipe(cx, cy + dy, cx, cy - dy, ms)
                "down" -> h.swipe(cx, cy - dy, cx, cy + dy, ms)
                "left" -> h.swipe(cx + dx, cy, cx - dx, cy, ms)
                "right" -> h.swipe(cx - dx, cy, cx + dx, cy, ms)
                else -> throw Fail("写 dir（up / down / left / right）或者 x1、y1、x2、y2")
            }
        }
        if (!ok) throw Fail("没滑成，再试一次")
        delay(500)
        return mapOf("ok" to true)
    }

    private suspend fun type(a: JsonObject): Map<String, Any?> {
        val h = hands()
        val text = a.s("text") ?: ""
        if (a.has("i")) {
            val e = h.byIndex(a.int("i")!!) ?: throw Fail("没有编号 ${a.int("i")} 的元素，先 look 一次")
            if (!e.node.isEditable) h.tapElem(e, false) else e.node.performAction(android.view.accessibility.AccessibilityNodeInfo.ACTION_FOCUS)
            delay(300)
        }
        val target = h.focusedInput() ?: (if (a.has("i")) h.byIndex(a.int("i")!!)?.node?.takeIf { it.isEditable } else null)
            ?: throw Fail("没有选中的输入框：先点一下输入框，或者写上输入框的编号 i")
        if (text.isNotEmpty() && !h.typeInto(target, text)) throw Fail("这个输入框写不进去")
        var entered = false
        if (a.b("enter")) {
            delay(200)
            entered = h.enter(h.focusedInput() ?: target)
        }
        delay(300)
        return mapOf("ok" to true, "enter" to if (a.b("enter")) entered else null).filterValues { it != null }
            .let { if (a.b("enter") && !entered) it + ("note" to "回车没按上，找到发送按钮点一下") else it }
    }

    private suspend fun key(k: String): Map<String, Any?> {
        val h = hands()
        val g = when (k) {
            "back" -> AccessibilityService.GLOBAL_ACTION_BACK
            "home" -> AccessibilityService.GLOBAL_ACTION_HOME
            "recents" -> AccessibilityService.GLOBAL_ACTION_RECENTS
            "notifications" -> AccessibilityService.GLOBAL_ACTION_NOTIFICATIONS
            "quick_settings" -> AccessibilityService.GLOBAL_ACTION_QUICK_SETTINGS
            else -> throw Fail("key 只能是 back / home / recents / notifications / quick_settings")
        }
        if (!h.performGlobalAction(g)) throw Fail("没按成")
        delay(400)
        return mapOf("ok" to true)
    }

    private fun launch(i: Intent) {
        // 在后台打开别的 App：无障碍服务开着时系统才允许
        if (Hands.me == null && !App.foreground) throw Fail(Perms.need("无障碍"))
        runCatching { (Hands.me ?: ctx).startActivity(i.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)) }
            .onFailure { throw Fail("打不开：${it.message}") }
    }

    private suspend fun openApp(a: JsonObject): Map<String, Any?> {
        val pm = ctx.packageManager
        val pkg = a.s("package")?.takeIf { it.isNotBlank() } ?: run {
            val name = a.s("name")?.trim().orEmpty()
            if (name.isEmpty()) throw Fail("写 package 或 name")
            val all = launchable()
            (all.firstOrNull { it.second.equals(name, true) } ?: all.firstOrNull { it.second.contains(name, true) })?.first
                ?: throw Fail("没找到叫「$name」的 App，用 apps 看看装了哪些")
        }
        val i = pm.getLaunchIntentForPackage(pkg) ?: throw Fail("$pkg 没装，或者不能直接打开")
        launch(i)
        delay(1200)
        return mapOf("ok" to true, "package" to pkg)
    }

    private suspend fun openUrl(url: String): Map<String, Any?> {
        launch(Intent(Intent.ACTION_VIEW, Uri.parse(url)))
        delay(1200)
        return mapOf("ok" to true)
    }

    private fun launchable(): List<Pair<String, String>> {
        val pm = ctx.packageManager
        val i = Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_LAUNCHER)
        @Suppress("DEPRECATION")
        return pm.queryIntentActivities(i, 0).map { it.activityInfo.packageName to it.loadLabel(pm).toString() }.distinctBy { it.first }
    }

    private fun apps(system: Boolean): List<Map<String, Any?>> {
        val pm = ctx.packageManager
        val stats = if (Perms.usage(ctx)) ctx.getSystemService(StorageStatsManager::class.java) else null
        val user = Process.myUserHandle()
        @Suppress("DEPRECATION")
        val list = pm.getInstalledPackages(0).mapNotNull { p ->
            val ai = p.applicationInfo ?: return@mapNotNull null
            val sys = ai.flags and ApplicationInfo.FLAG_SYSTEM != 0 && ai.flags and ApplicationInfo.FLAG_UPDATED_SYSTEM_APP == 0
            if (sys && !system) return@mapNotNull null
            val size = stats?.let { s ->
                runCatching { s.queryStatsForPackage(StorageManager.UUID_DEFAULT, p.packageName, user).let { it.appBytes + it.dataBytes + it.cacheBytes } }.getOrNull()
            }
            mapOf("package" to p.packageName, "name" to ai.loadLabel(pm).toString(), "system" to sys,
                "version" to p.versionName, "size" to size).filterValues { it != null }
        }
        return if (stats != null) list.sortedByDescending { (it["size"] as? Long) ?: 0L } else list.sortedBy { it["name"] as String }
    }

    private fun notifications(pkg: String?, limit: Int): Map<String, Any?> {
        val n = Notes.me ?: throw Fail(Perms.need("通知读取"))
        return mapOf("notifications" to n.list(pkg, limit.coerceIn(1, Notes.KEEP)))
    }

    // ---------- 文件 ----------

    private fun needFiles() { if (!Perms.files()) throw Fail(Perms.need("所有文件访问")) }

    private fun resolve(p: String): File {
        val t = p.trim()
        val f = when {
            t.isEmpty() || t == "/" || t == "~" -> root
            t == "/sdcard" || t.startsWith("/sdcard/") -> File(root, t.removePrefix("/sdcard").trimStart('/'))
            t.startsWith("/") -> File(t)
            else -> File(root, t)
        }
        return f.canonicalFile
    }

    private fun show(f: File): String {
        val r = root.canonicalPath
        return if (f.canonicalPath.startsWith("$r/")) f.canonicalPath.removePrefix("$r/") else if (f.canonicalPath == r) "/" else f.canonicalPath
    }

    private fun storage(): Map<String, Any?> {
        needFiles()
        val st = StatFs(root.path)
        val dirs = (root.listFiles() ?: emptyArray()).map { f ->
            mapOf("name" to f.name + if (f.isDirectory) "/" else "", "size" to if (f.isDirectory) du(f) else f.length())
        }.sortedByDescending { it["size"] as Long }
        return mapOf("total" to st.totalBytes, "free" to st.availableBytes, "dirs" to dirs)
    }

    private fun du(dir: File): Long {
        var sum = 0L
        val stack = ArrayDeque<File>().apply { add(dir) }
        var seen = 0
        while (stack.isNotEmpty() && seen < 500_000) {
            val d = stack.removeLast()
            for (c in d.listFiles() ?: continue) {
                seen++
                if (c.isDirectory) stack.add(c) else sum += c.length()
            }
        }
        return sum
    }

    private fun ls(path: String): Map<String, Any?> {
        needFiles()
        val d = resolve(path)
        if (!d.exists()) throw Fail("没有这个文件夹：${show(d)}")
        if (!d.isDirectory) return mapOf("path" to show(d), "entries" to listOf(entry(d)))
        val list = d.listFiles() ?: throw Fail("这个文件夹读不了：${show(d)}")
        return mapOf("path" to show(d), "entries" to list.sortedWith(compareBy({ !it.isDirectory }, { it.name.lowercase() })).take(1000).map { entry(it) },
            "more" to (list.size > 1000))
    }

    private fun entry(f: File) = mapOf("name" to f.name, "dir" to f.isDirectory, "size" to if (f.isDirectory) null else f.length(), "mtime" to f.lastModified() / 1000)
        .filterValues { it != null }

    private fun bigFiles(path: String, minMb: Double, limit: Int): Map<String, Any?> {
        needFiles()
        val d = resolve(path)
        val min = (minMb * 1024 * 1024).toLong()
        val found = mutableListOf<File>()
        val stack = ArrayDeque<File>().apply { add(d) }
        var seen = 0
        while (stack.isNotEmpty() && seen < 500_000) {
            val cur = stack.removeLast()
            for (c in cur.listFiles() ?: continue) {
                seen++
                if (c.isDirectory) stack.add(c) else if (c.length() >= min) found.add(c)
            }
        }
        return mapOf("files" to found.sortedByDescending { it.length() }.take(limit.coerceIn(1, 500)).map {
            mapOf("path" to show(it), "size" to it.length(), "mtime" to it.lastModified() / 1000)
        })
    }

    private fun deletable(f: File): String? {
        val r = root.canonicalPath
        val p = f.canonicalPath
        if (!p.startsWith("$r/")) return "只能删手机存储里的文件"
        val rel = p.removePrefix("$r/")
        val parts = rel.split('/')
        if (parts[0] == "Android" && parts.size <= 2) return "Android 文件夹不能删"
        return null
    }

    private fun delete(paths: List<String>): Map<String, Any?> {
        needFiles()
        if (paths.isEmpty()) throw Fail("没写 paths")
        val deleted = mutableListOf<String>()
        val errors = mutableListOf<Map<String, String>>()
        for (p in paths) {
            val f = resolve(p)
            val why = deletable(f) ?: if (!f.exists()) "没有这个文件" else null
            if (why != null) { errors.add(mapOf("path" to p, "error" to why)); continue }
            if (f.deleteRecursively()) deleted.add(show(f)) else errors.add(mapOf("path" to p, "error" to "删不掉"))
        }
        return mapOf("deleted" to deleted, "errors" to errors, "free" to StatFs(root.path).availableBytes)
    }

    private fun pull(paths: List<String>): Map<String, Any?> {
        needFiles()
        var total = 0L
        val out = paths.map { p ->
            val f = resolve(p)
            when {
                !f.isFile -> mapOf("path" to p, "error" to "没有这个文件")
                f.length() > PULL_ONE -> mapOf("path" to p, "error" to "超过 20 MB")
                total + f.length() > PULL_ALL -> mapOf("path" to p, "error" to "这次取的合计超过 40 MB，分几次取")
                else -> {
                    total += f.length()
                    mapOf("path" to show(f), "name" to f.name, "size" to f.length(), "data" to Base64.encodeToString(f.readBytes(), Base64.NO_WRAP))
                }
            }
        }
        return mapOf("files" to out)
    }

    private fun push(a: JsonObject): Map<String, Any?> {
        needFiles()
        val dir = resolve(a.s("to")?.takeIf { it.isNotBlank() } ?: Environment.DIRECTORY_DOWNLOADS)
        if (deletable(File(dir, "x")) != null) throw Fail("只能传到手机存储里")
        dir.mkdirs()
        val overwrite = a.b("overwrite")
        val files = a.a("files").mapNotNull { it as? JsonObject }
        if (files.isEmpty()) throw Fail("没有要传的文件")
        val targets = files.map { File(dir, File(it.s("name") ?: "file").name) }
        if (!overwrite) targets.firstOrNull { it.exists() }?.let { throw Fail("手机上已经有 ${show(it)}，要覆盖就设 overwrite") }
        val saved = files.zip(targets).map { (o, t) ->
            t.writeBytes(Base64.decode(o.s("data") ?: "", Base64.DEFAULT))
            android.media.MediaScannerConnection.scanFile(ctx, arrayOf(t.path), null, null)
            show(t)
        }
        return mapOf("saved" to saved)
    }
}
