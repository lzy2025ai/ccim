package im.ccim.app.phone

import android.app.AppOpsManager
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Environment
import android.os.PowerManager
import android.os.Process
import android.provider.Settings

/** 手机接入要的几项权限：开没开、去哪里开。 */
object Perms {
    fun accessibility(): Boolean = Hands.me != null

    fun files(): Boolean = if (Build.VERSION.SDK_INT >= 30) Environment.isExternalStorageManager() else true

    fun notifications(ctx: Context): Boolean {
        val flat = Settings.Secure.getString(ctx.contentResolver, "enabled_notification_listeners") ?: return false
        val me = ComponentName(ctx, Notes::class.java).flattenToString()
        return flat.split(":").any { it == me }
    }

    fun install(ctx: Context): Boolean = ctx.packageManager.canRequestPackageInstalls()

    fun usage(ctx: Context): Boolean {
        val ops = ctx.getSystemService(AppOpsManager::class.java)
        @Suppress("DEPRECATION")
        val mode = if (Build.VERSION.SDK_INT >= 29) ops.unsafeCheckOpNoThrow(AppOpsManager.OPSTR_GET_USAGE_STATS, Process.myUid(), ctx.packageName)
        else ops.checkOpNoThrow(AppOpsManager.OPSTR_GET_USAGE_STATS, Process.myUid(), ctx.packageName)
        return mode == AppOpsManager.MODE_ALLOWED
    }

    fun background(ctx: Context): Boolean =
        ctx.getSystemService(PowerManager::class.java).isIgnoringBatteryOptimizations(ctx.packageName)

    fun all(ctx: Context) = mapOf(
        "accessibility" to accessibility(), "files" to files(), "notifications" to notifications(ctx),
        "install" to install(ctx), "usage" to usage(ctx),
    )

    private fun pkgUri(ctx: Context) = Uri.parse("package:" + ctx.packageName)

    /** 跳到对应的系统设置页；专门的页打不开就退到本 App 的详情页。 */
    fun open(ctx: Context, which: String) {
        val i = when (which) {
            "accessibility" -> Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS)
            "files" -> if (Build.VERSION.SDK_INT >= 30) Intent(Settings.ACTION_MANAGE_APP_ALL_FILES_ACCESS_PERMISSION, pkgUri(ctx)) else null
            "notifications" -> Intent(Settings.ACTION_NOTIFICATION_LISTENER_SETTINGS)
            "install" -> Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, pkgUri(ctx))
            "usage" -> Intent(Settings.ACTION_USAGE_ACCESS_SETTINGS)
            "background" -> Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS, pkgUri(ctx))
            else -> null
        }
        val ok = i != null && runCatching { ctx.startActivity(i.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)) }.isSuccess
        if (!ok) runCatching {
            ctx.startActivity(Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, pkgUri(ctx)).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
        }
    }

    fun label(pm: PackageManager, pkg: String): String = runCatching {
        @Suppress("DEPRECATION") pm.getApplicationLabel(pm.getApplicationInfo(pkg, 0)).toString()
    }.getOrDefault(pkg)

    /** 动作要的权限没开时给 Agent 的话：说清楚请用户去 App 哪里开。 */
    fun need(what: String) = "这台手机还没打开「$what」。请用户在手机上的 ccim App 里：头像 → 手机接入 → 打开「$what」。"
}
