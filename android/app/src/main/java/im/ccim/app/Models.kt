package im.ccim.app

import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.contentOrNull

data class Agent(val id: String, val name: String, val avatar: String?, val base: String?, val role: String?, val busy: Boolean) {
    companion object {
        fun of(o: JsonObject) = Agent(o.s("id") ?: "", o.s("name") ?: "", o.s("avatar"), o.s("base"), o.s("role"), o.b("busy"))
    }
}

data class Machine(val id: String, val name: String, val online: Boolean)

data class ChatRow(
    val id: String,
    val title: String,
    val agent: String?,
    val agentName: String?,
    val temp: Boolean,
    val base: String?,
    val busy: Boolean,
    val unread: Boolean,
    val attention: String?,
    val brief: String?,
    val pinned: Boolean,
    val lastActive: String,
    val hidden: Boolean,
    val machine: String? = null,
) {
    companion object {
        fun of(o: JsonObject, machine: String? = null) = ChatRow(
            id = o.s("id") ?: "",
            title = o.s("title")?.takeIf { it.isNotBlank() } ?: "新对话",
            agent = o.s("agent"),
            agentName = o.s("agent_name"),
            temp = o.b("temp"),
            base = o.s("base"),
            busy = o.b("busy"),
            unread = o.b("unread"),
            attention = o.s("attention"),
            brief = o.s("brief"),
            pinned = o.has("pin"),
            lastActive = o.s("last_active") ?: "",
            // 侧边对话、@ 出去的、隐藏的不在列表里单独出现，和网页一致
            hidden = o.has("side_of") || o.has("mention_of") || o.b("hidden") || o.has("task_of"),
            machine = machine,
        )
    }
}

data class Tasks(val busy: List<ChatRow> = emptyList(), val waiting: List<ChatRow> = emptyList(), val waitingTotal: Int = 0)

/** 对话里的一条记录：直接留着原始 JSON，界面按 type 画。 */
data class Entry(val o: JsonObject) {
    val type get() = o.s("type") ?: ""
    val id get() = o.s("id")
    val text get() = o.s("text") ?: ""
}

data class Progress(val state: String, val steps: List<String>, val text: String, val said: String, val elapsed: Double?, val saidZh: String? = null) {
    val working get() = state == "working"

    companion object {
        fun of(o: JsonObject?): Progress? {
            o ?: return null
            val said = o.a("said").mapNotNull { (it as? kotlinx.serialization.json.JsonArray)?.getOrNull(1).str() }
            return Progress(o.s("state") ?: "working", o.a("steps").mapNotNull { it.str() }, o.s("text") ?: "",
                said.lastOrNull() ?: "", o.d("elapsed"), o.a("said_zh").lastOrNull().str()?.takeIf { it.isNotBlank() })
        }
    }
}

data class ChatDetail(
    val id: String,
    val title: String,
    val agent: String?,
    val agentName: String?,
    val base: String?,
    val busy: Boolean,
    val progress: Progress?,
    val log: List<Entry>,
    val machine: String?,
) {
    /** 还没发第一句的新对话。 */
    val draft get() = id.isEmpty()

    companion object {
        fun of(o: JsonObject, machine: String?) = ChatDetail(
            id = o.s("id") ?: "",
            title = o.s("title")?.takeIf { it.isNotBlank() } ?: "新对话",
            agent = o.s("agent"),
            agentName = o.s("agent_name"),
            base = o.s("base"),
            busy = o.b("busy"),
            progress = Progress.of(o.o("progress")),
            log = o.a("log").mapNotNull { (it as? JsonObject)?.let(::Entry) },
            machine = machine,
        )
    }
}

fun JsonElement?.str(): String? = (this as? JsonPrimitive)?.contentOrNull

val BASE_NAMES = mapOf(
    "claude" to "Claude Code", "codex" to "Codex", "dsh" to "DeepSeek Harness", "kimi" to "Kimi Code",
    "agy" to "Antigravity", "hermes" to "Hermes", "pi" to "Pi", "openclaw" to "OpenClaw",
)

fun baseName(b: String?) = BASE_NAMES[b ?: "claude"] ?: (b ?: "Claude Code")

/** 卡片正文是 Markdown，通知里只放纯文字。 */
fun plain(md: String): String = md
    .replace(Regex("```[\\s\\S]*?```"), " ")
    .replace(Regex("[*_`#>]+"), "")
    .replace(Regex("\\[([^\\]]*)]\\([^)]*\\)"), "$1")
    .replace(Regex("\\s+"), " ")
    .trim()
