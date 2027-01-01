package im.ccim.app

import android.content.Context
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import kotlinx.serialization.json.JsonObject

/** 在首页跟总台说的一句话，和它的安排：派给了谁、反问了什么、答了什么。 */
data class DeskTurn(
    val chat: String,
    val machine: String?,
    val text: String,
    val works: List<Entry> = emptyList(),
    val choices: Entry? = null,
    val answer: String = "",
    val busy: Boolean = true,
    val steps: Map<String, String> = emptyMap(),        // 派出去的对话 → 正在做的那一步
)

/** 总台（ccim/desk.py）：每台电脑一个固定的对话，用户直接说事，它判断交给谁。 */
object Desk {
    const val AGENT = "@desk"
    const val TITLE = "总台"
    const val AVATAR = "08-assistant"
    val face = Agent(AGENT, TITLE, AVATAR, null, null, false)

    private val p get() = App.ctx.getSharedPreferences("desk", Context.MODE_PRIVATE)
    private fun key(machine: String?) = machine ?: Api.machine ?: Store.home.value ?: "me"

    val turn = MutableStateFlow<DeskTurn?>(null)
    /** 这台电脑的总台对话编号；没用过总台就是 null。 */
    val id = MutableStateFlow<String?>(null)
    val last = MutableStateFlow("")

    fun load() {
        id.value = p.getString(key(null), null)
        last.value = p.getString("last", "") ?: ""
    }

    fun clear() {
        p.edit().clear().apply()
        id.value = null; last.value = ""; turn.value = null
    }

    fun isDesk(chat: String?) = chat != null && (chat == id.value || p.all.any { it.key != "last" && it.value == chat })

    /** 总台不在对话列表接口里：自己拼一行，放在列表上面。 */
    fun row(): ChatRow? = id.value?.let {
        ChatRow(it, TITLE, AGENT, null, false, "claude", turn.value?.busy == true, false, null, last.value.ifBlank { "交代事情、问进度" }, false, "", false)
    }

    suspend fun ensure(machine: String?): String {
        val r = withContext(Dispatchers.IO) { Api.post("/api/helper", jobj("kind" to "desk"), machine) }
        val c = r.s("id") ?: throw ApiError(0, "没连上总台，再试一次。")
        p.edit().putString(key(machine), c).apply()
        if (key(machine) == key(null)) id.value = c
        return c
    }

    /** 开始说话时就去取总台，说完直接发，不用再等。 */
    fun warm(machine: String?) {
        Store.scope.launch { runCatching { ensure(machine) } }
    }

    suspend fun say(text: String, machine: String?, ctx: String? = null) {
        val chat = p.getString(key(machine), null) ?: ensure(machine)
        turn.value = DeskTurn(chat, machine, text)
        try {
            post(chat, text, machine, ctx)
        } catch (e: ApiError) {
            if (e.status !in 400..499 || e.status == 401) { turn.value = null; throw e }
            try { post(ensure(machine), text, machine, ctx) }                 // 总台换过（删了重建）：取新的再发一次
            catch (e2: Exception) { turn.value = null; throw e2 }
        } catch (e: Exception) { turn.value = null; throw e }
    }

    private suspend fun post(chat: String, text: String, machine: String?, ctx: String?) {
        if (turn.value?.chat != chat) turn.value = turn.value?.copy(chat = chat)
        withContext(Dispatchers.IO) {
            Api.post("/api/chat/send", jobj("id" to chat, "text" to text, "files" to emptyList<Any>(), "ctx" to ctx, "voice" to (ctx == null)), machine)
        }
    }

    /** 反问的候选里点了一个（null：都不是）。和网页一样，编号放在 ctx 里，用户看不到。 */
    suspend fun pick(chat: String, machine: String?, item: JsonObject?) {
        val text = item?.let { "就是「${it.s("title")}」这件" } ?: "都不是，新开一个"
        val ctx = item?.let { "用户选的是对话 ${it.s("chat")}" } ?: "用户说候选的都不是，要新开一个对话"
        if (Store.open.value?.id == chat) Store.send(chat, text, emptyList(), machine, ctx = ctx)
        else say(text, machine, ctx)
    }

    fun close() { turn.value = null }

    fun apply(ev: JsonObject) {
        val type = ev.s("type")
        val chat = ev.s("chat") ?: return
        if (type == "answer" && isDesk(chat)) saveLast(ev.s("text") ?: "")
        val t = turn.value ?: return
        if (chat != t.chat) {                                                 // 派出去的对话走了一步
            if (type == "progress" && t.works.any { it.o.s("chat") == chat })
                ev.a("steps").lastOrNull().str()?.let { turn.value = t.copy(steps = t.steps + (chat to it)) }
            return
        }
        turn.value = when (type) {
            "work" -> t.put(Entry(ev))
            "choices" -> t.copy(choices = Entry(ev))
            "progress" -> t.copy(busy = ev.s("state") == "working")
            "idle" -> t.copy(busy = false)
            "answer" -> t.copy(busy = false, answer = ev.s("text") ?: "")
            else -> t
        }
    }

    private fun DeskTurn.put(e: Entry): DeskTurn {
        val i = works.indexOfFirst { it.id == e.id }
        return when {
            i >= 0 -> copy(works = works.toMutableList().apply { this[i] = e })
            e.o.s("state") == "working" -> copy(works = works + e)
            else -> this                                                      // 以前派的事做完了，不是这一句的
        }
    }

    private fun saveLast(text: String) {
        val one = plain(text).take(80)
        if (one.isBlank()) return
        last.value = one
        p.edit().putString("last", one).apply()
    }

    /** 推送断过：按总台的记录把这一句的安排补齐。 */
    suspend fun sync() {
        val t = turn.value ?: return
        val o = runCatching { withContext(Dispatchers.IO) { Api.get("/api/chat", mapOf("id" to t.chat), t.machine) } }.getOrNull() ?: return
        val log = o.a("log").mapNotNull { (it as? JsonObject)?.let(::Entry) }
        val from = log.indexOfLast { it.type == "user" && it.text == t.text }
        val now = turn.value?.takeIf { from >= 0 && it.text == t.text } ?: return      // 取的这会儿推送可能又更新过，在最新的上面改
        val after = log.drop(from + 1)
        turn.value = now.copy(works = after.filter { it.type == "work" }, choices = after.lastOrNull { it.type == "choices" },
            answer = after.lastOrNull { it.type == "answer" }?.text ?: "", busy = o.b("busy"))
    }

    suspend fun refresh() {
        load()
        sync()
    }
}
