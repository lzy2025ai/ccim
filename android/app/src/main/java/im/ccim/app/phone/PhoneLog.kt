package im.ccim.app.phone

import android.content.Context
import im.ccim.app.App
import im.ccim.app.JSON
import im.ccim.app.jobj
import im.ccim.app.obj
import im.ccim.app.s
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.serialization.json.JsonArray

/** 电脑上的 Agent 在这台手机上做过什么：最近 KEEP 条，存在本机。 */
object PhoneLog {
    data class Item(val time: Long, val by: String, val what: String, val ok: Boolean)

    private const val KEEP = 50
    private val prefs get() = App.ctx.getSharedPreferences("phone", Context.MODE_PRIVATE)
    val items = MutableStateFlow<List<Item>>(emptyList())

    fun load() {
        items.value = runCatching {
            JSON.parseToJsonElement(prefs.getString("log", "[]")!!).let { it as JsonArray }.mapNotNull { e ->
                val o = e.obj() ?: return@mapNotNull null
                Item(o.s("t")?.toLongOrNull() ?: 0, o.s("by") ?: "", o.s("what") ?: "", o.s("ok") != "false")
            }
        }.getOrDefault(emptyList())
    }

    @Synchronized
    fun add(by: String, what: String, ok: Boolean) {
        val list = (listOf(Item(System.currentTimeMillis(), by, what, ok)) + items.value).take(KEEP)
        items.value = list
        prefs.edit().putString("log", JsonArray(list.map {
            jobj("t" to it.time.toString(), "by" to it.by, "what" to it.what, "ok" to it.ok.toString())
        }).toString()).apply()
    }
}
