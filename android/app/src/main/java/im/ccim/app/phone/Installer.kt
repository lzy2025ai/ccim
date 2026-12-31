package im.ccim.app.phone

import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.pm.PackageInstaller
import android.net.Uri
import android.os.Build
import android.util.Base64
import im.ccim.app.App

/** 装、卸 App：交给系统的安装器，系统弹确认框，由 Agent 看屏幕点「安装」「确定」。 */
object Installer {
    @Volatile var last: String? = null      // 上一次安装、卸载的结果，status 动作带回去

    fun install(name: String, data: String, max: Long): Map<String, Any?> {
        val ctx = App.ctx
        if (!Perms.install(ctx)) throw Actions.Fail(Perms.need("安装应用"))
        if (Hands.me == null && !App.foreground) throw Actions.Fail(Perms.need("无障碍"))
        if (data.length / 4 * 3 > max) throw Actions.Fail("安装包超过 100 MB")
        val bytes = runCatching { Base64.decode(data, Base64.DEFAULT) }.getOrElse { throw Actions.Fail("安装包坏了") }
        val pi = ctx.packageManager.packageInstaller
        val params = PackageInstaller.SessionParams(PackageInstaller.SessionParams.MODE_FULL_INSTALL)
        if (Build.VERSION.SDK_INT >= 31) params.setRequireUserAction(PackageInstaller.SessionParams.USER_ACTION_NOT_REQUIRED)
        val id = pi.createSession(params)
        pi.openSession(id).use { s ->
            s.openWrite(name.ifBlank { "app.apk" }, 0, bytes.size.toLong()).use { it.write(bytes); s.fsync(it) }
            val flags = PendingIntent.FLAG_UPDATE_CURRENT or (if (Build.VERSION.SDK_INT >= 31) PendingIntent.FLAG_MUTABLE else 0)
            val cb = PendingIntent.getBroadcast(ctx, id, Intent(ctx, Done::class.java).putExtra("what", "安装 $name"), flags)
            last = null
            s.commit(cb.intentSender)
        }
        return mapOf("status" to "confirm", "note" to "系统弹出了安装确认，用 look 看一下再点安装；装完再用 status 看结果")
    }

    fun uninstall(pkg: String): Map<String, Any?> {
        val ctx = App.ctx
        runCatching { ctx.packageManager.getPackageInfo(pkg, 0) }.getOrElse { throw Actions.Fail("没装 $pkg") }
        if (Hands.me == null && !App.foreground) throw Actions.Fail(Perms.need("无障碍"))
        @Suppress("DEPRECATION")
        val i = Intent(Intent.ACTION_UNINSTALL_PACKAGE, Uri.parse("package:$pkg")).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        runCatching { (Hands.me ?: ctx).startActivity(i) }.onFailure { throw Actions.Fail("打不开卸载确认：${it.message}") }
        last = null
        return mapOf("status" to "confirm", "note" to "系统弹出了卸载确认，用 look 看一下再点确定")
    }

    /** 安装器的回调：要用户确认就把确认界面打开，结束了记下结果。 */
    class Done : BroadcastReceiver() {
        override fun onReceive(context: Context, intent: Intent) {
            val what = intent.getStringExtra("what") ?: "安装"
            when (intent.getIntExtra(PackageInstaller.EXTRA_STATUS, PackageInstaller.STATUS_FAILURE)) {
                PackageInstaller.STATUS_PENDING_USER_ACTION -> {
                    @Suppress("DEPRECATION")
                    val confirm = (if (Build.VERSION.SDK_INT >= 33) intent.getParcelableExtra(Intent.EXTRA_INTENT, Intent::class.java)
                    else intent.getParcelableExtra(Intent.EXTRA_INTENT)) ?: return
                    runCatching { (Hands.me ?: context).startActivity(confirm.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)) }
                    last = "$what：等确认"
                }
                PackageInstaller.STATUS_SUCCESS -> last = "$what：成功"
                else -> last = "$what：失败（${intent.getStringExtra(PackageInstaller.EXTRA_STATUS_MESSAGE) ?: "未知原因"}）"
            }
        }
    }
}
