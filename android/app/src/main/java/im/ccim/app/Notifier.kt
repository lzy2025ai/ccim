package im.ccim.app

import android.Manifest
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Bitmap
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import androidx.core.app.RemoteInput
import androidx.core.content.ContextCompat
import coil3.SingletonImageLoader
import coil3.request.ImageRequest
import coil3.request.SuccessResult
import coil3.request.allowHardware
import coil3.toBitmap
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeoutOrNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.jsonObject

object Notifier {
    const val LIVE_ID = 1
    private const val CH_LIVE = "live"
    private const val CH_REPLY = "reply"
    private const val CH_ASK = "ask"
    private lateinit var ctx: Context

    fun init(c: Context) {
        ctx = c
        val nm = c.getSystemService(NotificationManager::class.java)
        nm.createNotificationChannel(NotificationChannel(CH_ASK, "等你审批", NotificationManager.IMPORTANCE_HIGH))
        nm.createNotificationChannel(NotificationChannel(CH_REPLY, "回答完成", NotificationManager.IMPORTANCE_DEFAULT))
        nm.createNotificationChannel(NotificationChannel(CH_LIVE, "后台连接", NotificationManager.IMPORTANCE_MIN).apply { setShowBadge(false) })
    }

    private fun allowed() = ContextCompat.checkSelfPermission(ctx, Manifest.permission.POST_NOTIFICATIONS) == PackageManager.PERMISSION_GRANTED

    private fun openIntent(chat: String?, machine: String?): PendingIntent {
        val i = Intent(ctx, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP
            chat?.let { putExtra("chat", it) }
            machine?.let { putExtra("machine", it) }
        }
        return PendingIntent.getActivity(ctx, (chat ?: "").hashCode(), i, PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE)
    }

    fun live(c: Context, connected: Boolean): Notification =
        NotificationCompat.Builder(c, CH_LIVE)
            .setSmallIcon(R.drawable.ic_mark)
            .setContentTitle(if (connected) "已连接" else "正在连接")
            .setOngoing(true).setSilent(true).setShowWhen(false)
            .setPriority(NotificationCompat.PRIORITY_MIN)
            .setContentIntent(openIntent(null, null))
            .build()

    fun updateLive(c: Context, connected: Boolean) {
        if (allowed()) NotificationManagerCompat.from(c).notify(LIVE_ID, live(c, connected))
    }

    private fun replyId(chat: String) = ("r:$chat").hashCode()
    private fun askId(chat: String) = ("a:$chat").hashCode()

    fun cancel(chat: String) = NotificationManagerCompat.from(ctx).cancel(replyId(chat))
    fun cancelAsk(chat: String) = NotificationManagerCompat.from(ctx).cancel(askId(chat))

    private val io = CoroutineScope(SupervisorJob() + Dispatchers.IO)

    fun onEvent(ev: JsonObject) {
        if (App.foreground || !Api.loggedIn || !allowed()) return
        val chat = ev.s("chat") ?: return
        val machine = ev.s("_m")
        when (ev.s("type")) {
            "answer" -> if (ev.s("state") != "stopped") io.launch {
                val text = plain(ev.s("text") ?: "").ifBlank { if (ev.s("state") == "error") "出错了" else "回答完了" }
                reply(chat, machine, text)
            }
            "card" -> if (ev.a("buttons").isNotEmpty()) io.launch { ask(chat, machine, Entry(ev)) }
            "secret" -> if (ev.s("state") == "pending") io.launch { secret(chat, machine, ev) }
        }
    }

    private suspend fun titleOf(chat: String, machine: String?): Pair<String, ChatRow?> {
        Store.rowOf(chat)?.let { return it.title to it }
        val d = withTimeoutOrNull(5000) { runCatching { Api.get("/api/chat", mapOf("id" to chat), machine) }.getOrNull() }
        val row = d?.let { ChatRow.of(it) }
        return (row?.title ?: "ccim") to row
    }

    private suspend fun avatar(row: ChatRow?): Bitmap? {
        val url = Api.avatarUrl(Store.agentOf(row?.agent)?.avatar) ?: return null
        return withTimeoutOrNull(4000) {
            val r = SingletonImageLoader.get(ctx).execute(ImageRequest.Builder(ctx).data(url).size(144).allowHardware(false).build())
            (r as? SuccessResult)?.image?.toBitmap()
        }
    }

    private suspend fun reply(chat: String, machine: String?, text: String) {
        val (title, row) = titleOf(chat, machine)
        val input = RemoteInput.Builder(ActionReceiver.KEY_TEXT).setLabel("回复").build()
        val b = NotificationCompat.Builder(ctx, CH_REPLY)
            .setSmallIcon(R.drawable.ic_mark)
            .setContentTitle(title)
            .setContentText(text)
            .setStyle(NotificationCompat.BigTextStyle().bigText(text.take(600)))
            .setLargeIcon(avatar(row))
            .setAutoCancel(true)
            .setCategory(NotificationCompat.CATEGORY_MESSAGE)
            .setContentIntent(openIntent(chat, machine))
            .addAction(NotificationCompat.Action.Builder(0, "回复", ActionReceiver.intent(ctx, ActionReceiver.REPLY, chat, machine))
                .addRemoteInput(input).setAllowGeneratedReplies(false).build())
            .addAction(0, "标为已读", ActionReceiver.intent(ctx, ActionReceiver.SEEN, chat, machine))
        if (chat.startsWith("s-")) b.setSubText("定时任务")
        notify(replyId(chat), b.build())
    }

    private suspend fun ask(chat: String, machine: String?, card: Entry) {
        val (title, row) = titleOf(chat, machine)
        val body = plain(card.o.s("body") ?: "").ifBlank { card.o.s("title") ?: "需要你批准" }
        val b = NotificationCompat.Builder(ctx, CH_ASK)
            .setSmallIcon(R.drawable.ic_mark)
            .setContentTitle("$title · ${card.o.s("title") ?: "等你同意"}")
            .setContentText(body)
            .setStyle(NotificationCompat.BigTextStyle().bigText(body))
            .setLargeIcon(avatar(row))
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setCategory(NotificationCompat.CATEGORY_REMINDER)
            .setAutoCancel(true)
            .setContentIntent(openIntent(chat, machine))
        // 按钮顺序和卡片一样；通知上最多放三个
        card.o.a("buttons").take(3).forEachIndexed { i, btn ->
            val o = btn as? JsonObject ?: return@forEachIndexed
            val value = o.o("value") ?: return@forEachIndexed
            b.addAction(0, o.s("text") ?: "好", ActionReceiver.intent(ctx, ActionReceiver.CARD, chat, machine,
                card.id, value.toString(), i))
        }
        notify(askId(chat), b.build())
    }

    private suspend fun secret(chat: String, machine: String?, ev: JsonObject) {
        val (title, row) = titleOf(chat, machine)
        val body = listOfNotNull(ev.s("reason"), ev.s("command")).joinToString("：").ifBlank { "需要电脑的管理员权限" }
        val b = NotificationCompat.Builder(ctx, CH_ASK)
            .setSmallIcon(R.drawable.ic_mark)
            .setContentTitle("$title · 需要管理员权限")
            .setContentText(body)
            .setStyle(NotificationCompat.BigTextStyle().bigText(body))
            .setLargeIcon(avatar(row))
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setAutoCancel(true)
            .setContentIntent(openIntent(chat, machine))
        notify(askId(chat), b.build())
    }

    fun done(chat: String, ask: Boolean, text: String) {
        if (!allowed()) return
        val n = NotificationCompat.Builder(ctx, if (ask) CH_ASK else CH_REPLY)
            .setSmallIcon(R.drawable.ic_mark).setContentText(text).setSilent(true).setTimeoutAfter(4000).build()
        notify(if (ask) askId(chat) else replyId(chat), n)
    }

    @Suppress("MissingPermission")
    private fun notify(id: Int, n: Notification) {
        if (allowed()) NotificationManagerCompat.from(ctx).notify(id, n)
    }
}

/** 通知上的按钮：回复、标为已读、审批。 */
class ActionReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        val chat = intent.getStringExtra("chat") ?: return
        val machine = intent.getStringExtra("machine")
        val pending = goAsync()
        CoroutineScope(SupervisorJob() + Dispatchers.IO).launch {
            try {
                when (intent.action) {
                    REPLY -> {
                        val text = RemoteInput.getResultsFromIntent(intent)?.getCharSequence(KEY_TEXT)?.toString()?.trim()
                        if (!text.isNullOrEmpty()) {
                            runCatching { Api.post("/api/chat/send", jobj("id" to chat, "text" to text, "files" to emptyList<Any>()), machine) }
                                .onSuccess { Notifier.done(chat, false, "已发送") }
                                .onFailure { Notifier.done(chat, false, it.message ?: "没发出去") }
                        }
                    }
                    SEEN -> {
                        runCatching { Api.post("/api/chat/seen", jobj("id" to chat), machine) }
                        Notifier.cancel(chat)
                    }
                    CARD -> {
                        val value = intent.getStringExtra("value")?.let { JSON.parseToJsonElement(it).jsonObject } ?: return@launch
                        runCatching { Api.post("/api/chat/action", jobj("id" to chat, "mid" to intent.getStringExtra("mid"), "value" to value), machine) }
                            .onSuccess { r -> r.s("toast")?.let { Notifier.done(chat, true, it) } ?: Notifier.cancelAsk(chat) }
                            .onFailure { Notifier.done(chat, true, it.message ?: "没处理成功，打开对话再试") }
                        withContext(Dispatchers.Main) { Store.scheduleRefresh() }
                    }
                }
            } finally {
                pending.finish()
            }
        }
    }

    companion object {
        const val REPLY = "im.ccim.app.REPLY"
        const val SEEN = "im.ccim.app.SEEN"
        const val CARD = "im.ccim.app.CARD"
        const val KEY_TEXT = "text"

        fun intent(ctx: Context, action: String, chat: String, machine: String?, mid: String? = null, value: String? = null, idx: Int = 0): PendingIntent {
            val i = Intent(ctx, ActionReceiver::class.java).setAction(action).putExtra("chat", chat)
            machine?.let { i.putExtra("machine", it) }
            mid?.let { i.putExtra("mid", it) }
            value?.let { i.putExtra("value", it) }
            val flags = PendingIntent.FLAG_UPDATE_CURRENT or (if (action == REPLY) PendingIntent.FLAG_MUTABLE else PendingIntent.FLAG_IMMUTABLE)
            return PendingIntent.getBroadcast(ctx, (action + chat + idx).hashCode(), i, flags)
        }
    }
}
