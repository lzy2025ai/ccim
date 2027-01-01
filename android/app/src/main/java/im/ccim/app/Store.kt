package im.ccim.app

import android.content.Context
import androidx.compose.runtime.getValue
import androidx.compose.runtime.setValue
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.async
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.jsonObject
import java.io.File

/** App 里的数据：先显示本机存的上一份，再从电脑取新的；推送来了就地更新。 */
object Store {
    private lateinit var dir: File
    val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)

    val signedIn = MutableStateFlow(false)
    val chats = MutableStateFlow<List<ChatRow>>(emptyList())
    val next = MutableStateFlow<String?>(null)
    val tasks = MutableStateFlow(Tasks())
    /** 等你审批的对话里那张还没处理的卡片，列表上直接点同意、拒绝。 */
    val asks = MutableStateFlow<Map<String, Entry>>(emptyMap())
    val agents = MutableStateFlow<List<Agent>>(emptyList())
    val machines = MutableStateFlow<List<Machine>>(emptyList())
    val readyBases = MutableStateFlow<List<String>>(listOf("claude"))
    /** 没选电脑时接口用的那台（state 里的 me）。 */
    val home = MutableStateFlow<String?>(null)
    val refreshing = MutableStateFlow(false)
    val offline = MutableStateFlow<String?>(null)
    val open = MutableStateFlow<ChatDetail?>(null)
    /** 用别人共享的电脑：没有总台。 */
    val guest = MutableStateFlow(false)
    val toast = MutableSharedFlow<String>(extraBufferCapacity = 8)
    /** 开着几个底部面板：面板是单独一层，盖住页面上的轻提示，开着时轻提示改在面板里显示。 */
    val sheets = MutableStateFlow(0)

    fun init(ctx: Context) {
        dir = File(ctx.filesDir, "cache").apply { mkdirs() }
        signedIn.value = Api.loggedIn
        if (signedIn.value) loadCache()
    }

    fun signedOut() {
        scope.launch {
            signedIn.value = false
            Live.stop()
        }
    }

    fun signedInNow() {
        signedIn.value = true
        refresh(full = true)
    }

    fun clear() {
        chats.value = emptyList(); tasks.value = Tasks(); asks.value = emptyMap(); agents.value = emptyList()
        machines.value = emptyList(); open.value = null
        Talk.cancel(); Desk.clear()
        dir.listFiles()?.forEach { it.deleteRecursively() }
        dir.mkdirs()
    }

    /** 换电脑：账号面板和新对话页选的是同一个设置，一直记着。列表是按电脑取的，换了就清掉重取；写到一半的新对话留着。 */
    fun useMachine(id: String?) {
        if (id == Api.machine) return
        Api.machine = id
        chats.value = emptyList(); tasks.value = Tasks(); asks.value = emptyMap(); next.value = null
        listOf("chats.json", "tasks.json", "asks.json").forEach { cache(it).delete() }
        open.value?.takeIf { it.draft }?.let { open.value = it.copy(machine = id) }
        Desk.load()
        refresh(full = true)
    }

    fun agentOf(id: String?) = if (id == Desk.AGENT) Desk.face else id?.let { a -> agents.value.firstOrNull { it.id == a } }

    fun rowOf(id: String) = chats.value.firstOrNull { it.id == id }
        ?: tasks.value.waiting.firstOrNull { it.id == id } ?: tasks.value.busy.firstOrNull { it.id == id }
        ?: if (Desk.isDesk(id)) Desk.row()?.copy(id = id) else null

    // ---------- 缓存 ----------

    private fun cache(name: String) = File(dir, name)

    private fun saveCache(name: String, o: JsonObject) {
        runCatching { cache(name).writeText(o.toString()) }
    }

    private fun readCache(name: String): JsonObject? =
        runCatching { JSON.parseToJsonElement(cache(name).readText()).jsonObject }.getOrNull()

    private fun loadCache() {
        readCache("chats.json")?.let(::takeChats)
        readCache("tasks.json")?.let(::takeTasks)
        readCache("state.json")?.let(::takeState)
        readCache("asks.json")?.let { o -> asks.value = o.mapValues { Entry(it.value.jsonObject) } }
    }

    // ---------- 取数据 ----------

    private var lastState = 0L

    fun refresh(full: Boolean = false) {
        if (!signedIn.value) return
        scope.launch {
            refreshing.value = true
            try {
                coroutineScopeAll(full || System.currentTimeMillis() - lastState > 10 * 60_000)
                offline.value = null
            } catch (e: ApiError) {
                if (e.status != 401) offline.value = e.message
            } catch (e: Exception) {
                offline.value = "连不上服务器"
            } finally {
                refreshing.value = false
            }
        }
    }

    private suspend fun coroutineScopeAll(withState: Boolean) = withContext(Dispatchers.IO) {
        val from = Api.machine
        val c = async { Api.get("/api/chats") }
        val t = async { Api.get("/api/tasks", mapOf("limit" to "20")) }
        val s = if (withState) async { Api.get("/api/state") } else null
        val chatsJ = c.await(); val tasksJ = t.await(); val stateJ = s?.await()
        val stale = withContext(Dispatchers.Main) {
            if (Api.machine != from) return@withContext true   // 取的时候换了电脑：这份是原来那台的，不要
            takeChats(chatsJ); saveCache("chats.json", chatsJ)
            takeTasks(tasksJ); saveCache("tasks.json", tasksJ)
            if (stateJ != null) {
                val slim = jobj("agents" to stateJ.a("agents"), "machines" to stateJ.a("machines"), "bases" to stateJ.o("bases"), "me" to stateJ.s("me"), "guest" to stateJ.b("guest"),
                    "models" to stateJ.o("models"), "efforts" to stateJ.o("efforts"), "defaults" to stateJ.o("defaults"), "global" to stateJ.o("global"),
                    "machine_info" to stateJ.o("machine_info")?.let { mi -> JsonObject(mi.mapValues { (_, v) ->
                        val o = v as? JsonObject; jobj("models" to o.o("models"), "efforts" to o.o("efforts"), "defaults" to o.o("defaults"),
                            "global" to o.o("global"), "bases" to o.o("bases"), "os" to o.s("os")) }) })
                takeState(slim); saveCache("state.json", slim); lastState = System.currentTimeMillis()
            }
            false
        }
        if (!stale) { loadAsks(); Desk.sync() }
    }

    private fun takeChats(o: JsonObject) {
        chats.value = o.a("rows").mapNotNull { (it as? JsonObject)?.let { r -> ChatRow.of(r) } }.filter { !it.hidden }
        next.value = o.s("next")
    }

    private fun takeTasks(o: JsonObject) {
        fun rows(k: String) = o.a(k).mapNotNull { (it as? JsonObject)?.let { r -> ChatRow.of(r) } }
        // 接口的 waiting 含看过但没标已完成的（常有几百条），只留 attention 不为空的，其余回到按日期的分组里（#1106）
        val waiting = rows("waiting").filter { it.attention != null }
        tasks.value = Tasks(rows("busy"), waiting, o.d("fresh_total")?.toInt() ?: waiting.size)
    }

    private var stateRaw: JsonObject? = null

    /** 那台电脑的设置：经总控时在 machine_info 里，直连时在顶层。 */
    private fun infoOf(machine: String?): JsonObject? {
        val s = stateRaw ?: return null
        val mid = machine ?: home.value
        return s.o("machine_info")?.o(mid ?: "") ?: s
    }

    fun basesOf(machine: String?): List<String> {
        val b = infoOf(machine)?.o("bases") ?: stateRaw?.o("bases") ?: return readyBases.value
        return b.keys.filter { b.o(it).b("ready") }.ifEmpty { listOf("claude") }
    }

    fun runOpts(base: String, machine: String?): RunOpts {
        val info = infoOf(machine)
        val top = stateRaw
        val px = if (base == "claude") "" else "codex_"
        val ms = (info?.o("models") ?: top?.o("models"))?.a(base)?.mapNotNull { (it as? kotlinx.serialization.json.JsonArray)?.let { r ->
            val v = r.getOrNull(0).str() ?: return@let null; v to (r.getOrNull(1).str() ?: v) } } ?: emptyList()
        val models = if (ms.isNotEmpty() || base != "claude") ms else CLAUDE_MODELS
        val g = info?.o("global") ?: top?.o("global")
        val dfl = (info?.o("defaults") ?: top?.o("defaults"))?.a(base)
        val dm = g.s(px + "model") ?: dfl?.getOrNull(0).str()
        val de = g.s(px + "effort") ?: dfl?.getOrNull(1).str()
        var efforts = EFFORTS[base] ?: emptyList()
        if (base == "codex") (info?.o("efforts") ?: top?.o("efforts"))?.o("codex")?.a(dm ?: "")?.mapNotNull { it.str() }?.takeIf { it.isNotEmpty() }?.let { efforts = it }
        return RunOpts(models, efforts, dm, de)
    }

    /** 改正在用的对话的模型、思考深度、权限（/api/chat/set）。 */
    suspend fun setChat(key: String, value: Any?) {
        val cur = open.value ?: return
        val o = withContext(Dispatchers.IO) { Api.post("/api/chat/set", jobj("id" to cur.id, "key" to key, "value" to value), cur.machine) }
        open.value?.takeIf { it.id == cur.id }?.let { d ->
            open.value = d.copy(
                model = o.s("model") ?: d.model, effort = o.s("effort") ?: d.effort,
                modelCustom = if (o.has("model_custom")) o.b("model_custom") else d.modelCustom,
                effortCustom = if (o.has("effort_custom")) o.b("effort_custom") else d.effortCustom,
                perm = if (o.containsKey("perm")) o.s("perm") else d.perm,
                permOnce = if (o.has("perm_once")) o.b("perm_once") else d.permOnce,
            )
        }
    }

    private fun takeState(o: JsonObject) {
        stateRaw = o
        agents.value = o.a("agents").mapNotNull { (it as? JsonObject)?.let(Agent::of) }.filter { it.id.isNotBlank() }
        machines.value = o.a("machines").mapNotNull { m ->
            (m as? JsonObject)?.let { Machine(it.s("id") ?: "", it.s("name") ?: "", it.b("online"), o.o("machine_info")?.o(it.s("id") ?: "")?.s("os")) }
        }.filter { it.id.isNotBlank() }
        home.value = o.s("me")
        guest.value = o.b("guest")
        Desk.load()
        val bases = o.o("bases")
        if (bases != null) readyBases.value = bases.keys.filter { bases.o(it).b("ready") }.ifEmpty { listOf("claude") }
    }

    /** 等你审批的几个对话：取出还没处理的那张卡片。 */
    private suspend fun loadAsks() {
        val from = Api.machine
        val ids = tasks.value.waiting.filter { it.attention == "ask" }.take(5).map { it.id }
        val found = mutableMapOf<String, Entry>()
        for (id in ids) {
            runCatching {
                val d = withContext(Dispatchers.IO) { Api.get("/api/chat", mapOf("id" to id)) }
                pendingCard(d.a("log").mapNotNull { (it as? JsonObject)?.let(::Entry) })?.let { found[id] = it }
            }
        }
        if (Api.machine != from) return
        asks.value = found
        saveCache("asks.json", JsonObject(found.mapValues { it.value.o }))
    }

    fun pendingCard(log: List<Entry>): Entry? =
        log.lastOrNull { it.type == "card" }?.takeIf { it.o.a("buttons").isNotEmpty() }

    fun loadMore() {
        val cursor = next.value ?: return
        val from = Api.machine
        next.value = null
        scope.launch {
            runCatching { withContext(Dispatchers.IO) { Api.get("/api/chats", mapOf("before" to cursor)) } }
                .onSuccess { o ->
                    if (Api.machine != from) return@onSuccess
                    val more = o.a("rows").mapNotNull { (it as? JsonObject)?.let { r -> ChatRow.of(r) } }.filter { !it.hidden }
                    val have = chats.value.map { it.id }.toSet()
                    chats.value = chats.value + more.filter { it.id !in have }
                    next.value = o.s("next")
                }
                .onFailure { if (Api.machine == from) next.value = cursor }
        }
    }

    suspend fun search(q: String): List<ChatRow> = withContext(Dispatchers.IO) {
        Api.get("/api/chats", mapOf("q" to q)).a("rows").mapNotNull { (it as? JsonObject)?.let { r -> ChatRow.of(r) } }
            .filter { !it.hidden }
    }

    // ---------- 对话 ----------

    private fun chatFile(id: String) = File(dir, "chat-" + id.replace(Regex("[^A-Za-z0-9_.-]"), "_") + ".json")

    fun openChat(id: String, machine: String?) {
        val cached = runCatching { JSON.parseToJsonElement(chatFile(id).readText()).jsonObject }.getOrNull()
        val row = rowOf(id)
        open.value = cached?.let { ChatDetail.of(it, machine) }
            ?: ChatDetail(id, row?.title ?: "", row?.agent, row?.agentName, row?.base, row?.busy ?: false, null, emptyList(), machine)
        reloadChat()
        seen(id, machine)
    }

    fun reloadChat() {
        val cur = open.value ?: return
        if (cur.draft) return
        scope.launch {
            runCatching { withContext(Dispatchers.IO) { Api.get("/api/chat", mapOf("id" to cur.id), cur.machine) } }
                .onSuccess { o ->
                    if (open.value?.id != cur.id) return@onSuccess
                    val local = open.value?.log?.filter { it.o.b("_local") } ?: emptyList()
                    val d = ChatDetail.of(o, cur.machine)
                    open.value = d.copy(log = d.log + local.filter { l -> d.log.none { it.type == "user" && it.text == l.text } })
                    withContext(Dispatchers.IO) { trimChatCache(); chatFile(cur.id).writeText(o.toString()) }
                }
                .onFailure { if (it !is ApiError || it.status != 401) toast.tryEmit(it.message ?: "连不上服务器") }
        }
    }

    private fun trimChatCache() {
        val files = dir.listFiles { f -> f.name.startsWith("chat-") }?.sortedByDescending { it.lastModified() } ?: return
        files.drop(30).forEach { it.delete() }
    }

    /** 新对话页上写到一半的东西：从「接着做」点进别的对话再返回时还在。 */
    class DraftState(base: String, machine: String?) {
        var text by androidx.compose.runtime.mutableStateOf("")
        var base by androidx.compose.runtime.mutableStateOf(base)
        var machine by androidx.compose.runtime.mutableStateOf(machine)
        var dir by androidx.compose.runtime.mutableStateOf("")
        var model by androidx.compose.runtime.mutableStateOf("")
        var effort by androidx.compose.runtime.mutableStateOf("")
        var perm by androidx.compose.runtime.mutableStateOf<String?>(null)
        val picked = androidx.compose.runtime.mutableStateListOf<Agent>()
    }
    var draftState: DraftState? = null
    /** 从新对话页点进去的对话：返回时回到新对话页。 */
    private var backToDraft: ChatDetail? = null

    fun openFromDraft(id: String, machine: String?) {
        backToDraft = open.value?.takeIf { it.draft }
        openChat(id, machine)
    }

    fun closeChat() {
        val back = backToDraft
        backToDraft = null
        if (back != null && open.value?.draft == false) { open.value = back; return }
        open.value = null
        draftState = null
    }

    fun seen(id: String, machine: String?) {
        scope.launch {
            runCatching { withContext(Dispatchers.IO) { Api.post("/api/chat/seen", jobj("id" to id), machine) } }
            chats.value = chats.value.map { if (it.id == id) it.copy(unread = false) else it }
            Notifier.cancel(id)
        }
    }

    /** to：@ 到的 Agent，有就走 mention，和网页一样。 */
    suspend fun send(id: String, text: String, files: List<JsonObject>, machine: String?, to: List<String> = emptyList(),
                     voice: Boolean = false, ctx: String? = null) {
        val cur = open.value
        if (cur?.id == id) {
            val local = Entry(jobj("type" to "user", "text" to text, "files" to files.map { jobj("name" to it.s("name")) },
                "_local" to true, "at" to System.currentTimeMillis() / 1000.0))
            open.value = cur.copy(log = cur.log + local, busy = true)
        }
        try {
            withContext(Dispatchers.IO) {
                if (to.isEmpty()) Api.post("/api/chat/send", jobj("id" to id, "text" to text, "files" to files, "voice" to voice, "ctx" to ctx), machine)
                else Api.post("/api/chat/mention", jobj("id" to id, "text" to text, "files" to files, "to" to to), machine)
            }
        } catch (e: Exception) {
            open.value?.takeIf { it.id == id }?.let { d -> open.value = d.copy(log = d.log.filter { !(it.o.b("_local") && it.text == text) }) }
            throw e
        }
    }

    suspend fun stop(id: String, machine: String?) {
        withContext(Dispatchers.IO) { Api.post("/api/chat/stop", jobj("id" to id), machine) }
    }

    suspend fun action(chat: String, card: Entry, value: JsonObject, machine: String?): String? {
        val r = withContext(Dispatchers.IO) {
            Api.post("/api/chat/action", jobj("id" to chat, "mid" to card.id, "value" to value), machine)
        }
        asks.value = asks.value - chat
        Notifier.cancelAsk(chat)
        scheduleRefresh()
        return r.s("toast")
    }

    suspend fun secretRun(chat: String, id: String, machine: String?) {
        withContext(Dispatchers.IO) { Api.post("/api/chat/secret", jobj("id" to id, "run" to true), machine) }
    }

    suspend fun newChat(agent: String?, base: String?, dir: String? = null, machine: String? = null): String {
        val body = if (agent != null) jobj("agent" to agent)
            else jobj("temp" to if (dir.isNullOrBlank()) jobj("base" to base) else jobj("base" to base, "dir" to dir))
        val r = withContext(Dispatchers.IO) { Api.post("/api/chat/new", body, machine) }
        return r.s("id") ?: throw ApiError(0, "没建成，再试一次。")
    }

    /** 新对话先是一页空白对话，发第一句时才真的建（和网页的新对话一样）。 */
    fun newDraft() {
        backToDraft = null
        draftState = null
        open.value = ChatDetail("", "新对话", null, null, readyBases.value.firstOrNull() ?: "claude", false, null, emptyList(), Api.machine)
    }

    suspend fun startDraft(text: String, files: List<JsonObject>, to: List<String>, base: String, dir: String?, machine: String?,
                           model: String? = null, effort: String? = null, perm: String? = null) {
        val temp = mutableMapOf<String, Any?>("base" to base)
        if (!dir.isNullOrBlank()) temp["dir"] = dir
        if (!model.isNullOrBlank()) temp["model"] = model
        if (!effort.isNullOrBlank()) temp["effort"] = effort
        val id = withContext(Dispatchers.IO) { Api.post("/api/chat/new", jobj("temp" to temp), machine) }.s("id")
            ?: throw ApiError(0, "没建成，再试一次。")
        if (perm != null && base == "claude") runCatching {
            withContext(Dispatchers.IO) { Api.post("/api/chat/set", jobj("id" to id, "key" to "perm", "value" to perm), machine) }
        }
        open.value?.takeIf { it.draft }?.let { open.value = it.copy(id = id, base = base, machine = machine) }
        draftState = null
        send(id, text, files, machine, to)
        refresh()
        reloadChat()
    }

    suspend fun recentDirs(machine: String?): List<Pair<String, String>> = withContext(Dispatchers.IO) {
        Api.get("/api/recent", machine = machine).a("folders").mapNotNull { (it as? JsonObject)?.let { f -> (f.s("path") ?: return@let null) to (f.s("home") ?: f.s("path")!!) } }
    }

    data class Dirs(val path: String, val parent: String?, val home: String?, val dirs: List<String>)

    suspend fun dirs(path: String, machine: String?): Dirs = withContext(Dispatchers.IO) {
        val o = Api.get("/api/dirs", mapOf("path" to path), machine)
        Dirs(o.s("path") ?: path, o.s("parent"), o.s("home"), o.a("dirs").mapNotNull { it.str() })
    }

    // ---------- 推送 ----------

    private var pending: Job? = null

    fun scheduleRefresh() {
        pending?.cancel()
        pending = scope.launch { delay(1200); refresh() }
    }

    private val LOG_TYPES = setOf("user", "answer", "note", "card", "mention", "file", "secret", "app", "chatlog", "work", "choices")

    fun apply(ev: JsonObject) {
        val type = ev.s("type") ?: return
        val chat = ev.s("chat") ?: return
        Desk.apply(ev)
        open.value?.takeIf { it.id == chat }?.let { open.value = applyTo(it, type, ev) }
        when (type) {
            "progress" -> {
                val working = ev.s("state") == "working"
                if (chats.value.any { it.id == chat && it.busy != working }) {
                    chats.value = chats.value.map { if (it.id == chat) it.copy(busy = working) else it }
                }
                if (!working) scheduleRefresh()
            }
            "brief" -> chats.value = chats.value.map { if (it.id == chat) it.copy(brief = ev.s("brief") ?: it.brief) else it }
            "idle" -> scheduleRefresh()
            in LOG_TYPES -> {
                scheduleRefresh()
                if (type == "answer" && open.value?.id == chat && App.foreground) seen(chat, open.value?.machine)
            }
        }
    }

    private fun applyTo(d: ChatDetail, type: String, ev: JsonObject): ChatDetail {
        val e = Entry(JsonObject(ev.filterKeys { it != "chat" && it != "_m" }))
        return when (type) {
            "progress" -> {
                val p = Progress.of(ev)
                d.copy(progress = p?.takeIf { it.working }, busy = p?.working == true)
            }
            "idle" -> d.copy(busy = false, progress = null)
            "user" -> {
                val i = d.log.indexOfFirst { it.o.b("_local") && it.text == e.text }
                val log = if (i >= 0) d.log.toMutableList().apply { this[i] = e } else if (e.id != null && d.log.any { it.id == e.id }) d.log else d.log + e
                d.copy(log = log)
            }
            "answer" -> d.copy(log = d.log + e, busy = false, progress = null)
            "card", "mention", "secret", "work", "choices" -> {
                val i = if (e.id != null) d.log.indexOfFirst { it.type == type && it.id == e.id } else -1
                d.copy(log = if (i >= 0) d.log.toMutableList().apply { this[i] = e } else d.log + e)
            }
            in LOG_TYPES -> d.copy(log = d.log + e)
            else -> d
        }
    }
}
