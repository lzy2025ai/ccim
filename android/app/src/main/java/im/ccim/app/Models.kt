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

data class Machine(val id: String, val name: String, val online: Boolean, val os: String? = null)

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

/** waiting 只放要你处理的（等你确认、出错停下、没看过的回答）；fresh 是它们的总数，同网页的「新回答」（#1106）。 */
data class Tasks(val busy: List<ChatRow> = emptyList(), val waiting: List<ChatRow> = emptyList(), val fresh: Int = 0)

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
    val model: String? = null,
    val effort: String? = null,
    val modelCustom: Boolean = false,
    val effortCustom: Boolean = false,
    /** 权限：null 自动、ask 逐条确认、free 全部放行；permOk 为 false 时这个对话不能改。 */
    val perm: String? = null,
    val permOk: Boolean = false,
    val permOnce: Boolean = true,
) {
    /** 还没发第一句的新对话。 */
    val draft get() = id.isEmpty()

    companion object {
        fun of(o: JsonObject, machine: String?) = ChatDetail(
            id = o.s("id") ?: "",
            title = o.s("title")?.takeIf { it.isNotBlank() } ?: "新对话",
            agent = if (Desk.isDesk(o.s("id"))) Desk.AGENT else o.s("agent"),
            agentName = o.s("agent_name"),
            base = o.s("base"),
            busy = o.b("busy"),
            progress = Progress.of(o.o("progress")),
            log = o.a("log").mapNotNull { (it as? JsonObject)?.let(::Entry) },
            machine = machine,
            model = o.s("model"), effort = o.s("effort"),
            modelCustom = o.b("model_custom"), effortCustom = o.b("effort_custom"),
            perm = o.s("perm"), permOk = o.b("perm_ok") && (o.s("base") ?: "claude") == "claude",
            permOnce = o["perm_once"]?.let { (it as? JsonPrimitive)?.contentOrNull != "false" } ?: true,
        )
    }
}

fun JsonElement?.str(): String? = (this as? JsonPrimitive)?.contentOrNull

val BASE_NAMES = mapOf(
    "claude" to "Claude Code", "codex" to "Codex", "dsh" to "DeepSeek Harness", "kimi" to "Kimi Code",
    "agy" to "Antigravity", "hermes" to "Hermes", "pi" to "Pi", "openclaw" to "OpenClaw",
)

/** 一台电脑上某个底座能选的模型、思考深度和默认值（取自 state 的 machine_info）。 */
data class RunOpts(val models: List<Pair<String, String>>, val efforts: List<String>, val defModel: String?, val defEffort: String?)

val CLAUDE_MODELS = listOf("opus" to "Opus", "sonnet" to "Sonnet", "haiku" to "Haiku", "fable" to "Fable")
val EFFORTS = mapOf("claude" to listOf("low", "medium", "high", "xhigh", "max"), "codex" to listOf("minimal", "low", "medium", "high", "xhigh"))
val EFFORT_DESC = mapOf("minimal" to "几乎不思考，最快", "low" to "快，适合简单的事", "medium" to "日常够用", "high" to "想得更周全",
    "xhigh" to "更深入", "max" to "最深入，最慢", "ultra" to "想得很深，还会把任务分给子 Agent 并行做")
/** 权限三档，和网页一样。 */
val PERMS = listOf(Triple(null, "自动", "高风险的操作先问你"), Triple("ask", "逐条确认", "改文件、跑命令前都先问你"), Triple("free", "全部放行", "什么都不问，直接做"))
fun permName(p: String?) = PERMS.firstOrNull { it.first == p }?.second ?: "自动"

/** claude-opus-5-5 → Opus 5.5；列表里有的用列表里的名字。 */
fun modelName(m: String?, list: List<Pair<String, String>> = emptyList()): String {
    if (m.isNullOrBlank()) return "默认"
    list.firstOrNull { it.first == m }?.let { return it.second }
    val one = if ("[1m]" in m) " 1M" else ""
    val b = m.replace("[1m]", "")
    list.firstOrNull { it.first.replace("[1m]", "") == b }?.let { return it.second + one }
    val hit = CLAUDE_MODELS.firstOrNull { (k, _) -> b == k || b.startsWith("claude-$k") } ?: return m
    val v = Regex("-(\\d+)(?:-(\\d{1,2}))?(?:-\\d{8})?$").find(b)
    return hit.second + (v?.let { " " + it.groupValues[1] + (it.groupValues[2].takeIf { g -> g.isNotEmpty() }?.let { g -> ".$g" } ?: "") } ?: "") + one
}

fun baseName(b: String?) = BASE_NAMES[b ?: "claude"] ?: (b ?: "Claude Code")

/** 卡片正文是 Markdown，通知里只放纯文字。 */
fun plain(md: String): String = md
    .replace(Regex("```[\\s\\S]*?```"), " ")
    .replace(Regex("[*_`#>]+"), "")
    .replace(Regex("\\[([^\\]]*)]\\([^)]*\\)"), "$1")
    .replace(Regex("\\s+"), " ")
    .trim()
