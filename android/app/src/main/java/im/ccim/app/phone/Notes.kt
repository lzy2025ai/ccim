package im.ccim.app.phone

import android.app.Notification
import android.service.notification.NotificationListenerService
import android.service.notification.StatusBarNotification

/** 读通知：用户在系统设置里允许后，新来的通知记在内存里（最多 KEEP 条），给 Agent 查。 */
class Notes : NotificationListenerService() {
    override fun onListenerConnected() { me = this }
    override fun onListenerDisconnected() { if (me === this) me = null }

    override fun onNotificationPosted(sbn: StatusBarNotification?) {
        val n = sbn?.let { item(it) } ?: return
        if (n["text"] == null && n["title"] == null) return
        synchronized(recent) {
            recent.removeAll { it["key"] == n["key"] && it["text"] == n["text"] }
            recent.add(0, n)
            while (recent.size > KEEP) recent.removeAt(recent.size - 1)
        }
    }

    private fun item(sbn: StatusBarNotification): Map<String, Any?> {
        val ex = sbn.notification.extras
        val text = ex.getCharSequence(Notification.EXTRA_BIG_TEXT) ?: ex.getCharSequence(Notification.EXTRA_TEXT)
        val lines = ex.getCharSequenceArray(Notification.EXTRA_TEXT_LINES)?.joinToString("\n")
        return mapOf(
            "key" to sbn.key,
            "package" to sbn.packageName,
            "app" to label(sbn.packageName),
            "title" to ex.getCharSequence(Notification.EXTRA_TITLE)?.toString(),
            "text" to (lines?.takeIf { it.isNotBlank() } ?: text?.toString()),
            "time" to sbn.postTime,
        )
    }

    private fun label(pkg: String): String = Perms.label(packageManager, pkg)

    /** 现在还在通知栏里的 + 记下的，按时间新的在前。 */
    fun list(pkg: String?, limit: Int): List<Map<String, Any?>> {
        val now = runCatching { activeNotifications.map { item(it) } }.getOrDefault(emptyList())
        val all = synchronized(recent) { (now + recent).toList() }
        return all.distinctBy { "${it["key"]}|${it["text"]}" }
            .filter { pkg.isNullOrBlank() || it["package"] == pkg || (it["app"] as? String)?.contains(pkg, true) == true }
            .sortedByDescending { it["time"] as? Long ?: 0L }
            .take(limit)
            .map { it - "key" }
    }

    companion object {
        const val KEEP = 300
        @Volatile var me: Notes? = null
        private val recent = mutableListOf<Map<String, Any?>>()
    }
}
