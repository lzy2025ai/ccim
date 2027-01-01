package im.ccim.app.ui

import android.Manifest
import android.content.Intent
import android.net.Uri
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.PickVisualMediaRequest
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.background
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.foundation.border
import androidx.compose.foundation.gestures.awaitEachGesture
import androidx.compose.foundation.gestures.awaitFirstDown
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.imePadding
import androidx.compose.foundation.layout.navigationBarsPadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.statusBarsPadding
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.LazyRow
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.BasicTextField
import androidx.compose.foundation.text.selection.SelectionContainer
import androidx.compose.material3.DropdownMenu
import androidx.compose.material3.DropdownMenuItem
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateListOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.foundation.gestures.detectTapGestures
import androidx.compose.foundation.gestures.detectTransformGestures
import androidx.compose.runtime.DisposableEffect
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.draw.clip
import androidx.compose.ui.draw.shadow
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.SolidColor
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import coil3.compose.AsyncImage
import com.mikepenz.markdown.m3.Markdown
import com.mikepenz.markdown.m3.markdownColor
import com.mikepenz.markdown.m3.markdownTypography
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.ui.text.font.FontFamily
import im.ccim.app.Desk
import im.ccim.app.b
import im.ccim.app.Prefs
import im.ccim.app.Talk
import im.ccim.app.TalkTo
import im.ccim.app.Agent
import im.ccim.app.Api
import im.ccim.app.ChatDetail
import im.ccim.app.Entry
import im.ccim.app.Files
import im.ccim.app.Progress
import im.ccim.app.Store
import im.ccim.app.Voice
import im.ccim.app.a
import im.ccim.app.d
import im.ccim.app.has
import im.ccim.app.s
import im.ccim.app.str
import im.ccim.app.modelName
import im.ccim.app.permName
import kotlinx.coroutines.launch
import kotlinx.serialization.json.JsonObject

private data class Pending(val uri: Uri, val name: String, val image: Boolean, var file: JsonObject? = null, var error: String? = null)

@Composable
fun ChatScreen(onBack: () -> Unit) {
    val detail by Store.open.collectAsState()
    val d = detail ?: return
    val ctx = LocalContext.current
    val scope = rememberCoroutineScope()
    // 新对话的输入和设置存在 Store 里，点进别的对话再回来还在；普通对话每个对话一份
    val ds = remember(d.id) {
        if (d.draft) Store.draftState ?: Store.DraftState(d.base ?: "claude", d.machine).also { Store.draftState = it }
        else Store.DraftState(d.base ?: "claude", d.machine)
    }
    var text by ds::text
    val files = remember(d.id) { mutableStateListOf<Pending>() }
    var sending by remember { mutableStateOf(false) }
    var menu by remember { mutableStateOf(false) }
    val list = rememberLazyListState()
    val agent = Store.agentOf(d.agent)
    val desk = d.agent == Desk.AGENT
    // 撤回的、说到一半被打断的那句，放进来接着改
    val draft by Talk.draft.collectAsState()
    LaunchedEffect(draft, d.id) {
        draft?.takeIf { it.first == d.id }?.let { text = if (text.isBlank()) it.second else text.trimEnd() + "\n" + it.second; Talk.draft.value = null }
    }

    fun addFiles(uris: List<Uri>) {
        for (u in uris) {
            val info = Files.info(ctx, u)
            val p = Pending(u, info.name, Files.isImage(info.name) || ctx.contentResolver.getType(u)?.startsWith("image/") == true)
            files.add(p)
            val to = if (d.draft) ds.machine else d.machine
            fun moved() = d.draft && ds.machine != to   // 传的时候换了电脑：已经往新的那台重传了
            scope.launch {
                runCatching { Files.upload(ctx, u, to) }
                    .onSuccess { f -> if (moved()) return@onSuccess; val i = files.indexOf(p); if (i >= 0) files[i] = p.copy(file = f) }
                    .onFailure { e -> if (moved()) return@onFailure; val i = files.indexOf(p); if (i >= 0) files[i] = p.copy(error = e.message ?: "没传上去") }
            }
        }
    }
    val pickMedia = rememberLauncherForActivityResult(ActivityResultContracts.PickMultipleVisualMedia(9)) { addFiles(it) }
    val pickFile = rememberLauncherForActivityResult(ActivityResultContracts.OpenMultipleDocuments()) { addFiles(it) }

    // 新对话：用哪个底座、哪台电脑、哪个文件夹、模型、思考深度、权限（发第一句时才建对话）
    var base by ds::base
    var machine by ds::machine
    var dir by ds::dir
    var model by ds::model
    var effort by ds::effort
    var perm by ds::perm
    val picked = ds.picked   // @ 到的 Agent，输入框里显示成带头像的小标签
    var pick by remember { mutableStateOf<String?>(null) }   // 打开的选择面板：run / machine / dir / agent
    val agents by Store.agents.collectAsState()
    Store.machines.collectAsState().value   // state 取回来后重算默认模型
    val runBase = if (d.draft) base else d.base ?: "claude"
    val opts = Store.runOpts(runBase, if (d.draft) machine else d.machine)

    fun send() {
        val t = text.trim()
        val ready = files.mapNotNull { it.file }
        if (t.isEmpty() && ready.isEmpty() || sending) return
        if (files.any { it.file == null && it.error == null }) { Store.toast.tryEmit("文件还在上传"); return }
        val to = (picked.map { it.id } + agents.filter { it.id != d.agent && "@" + it.name in t }.map { it.id }).distinct()
        sending = true
        scope.launch {
            runCatching {
                if (d.draft) Store.startDraft(t, ready, to, base, dir.ifBlank { null }, machine, model, effort, perm)
                else Store.send(d.id, t, ready, d.machine, to)
            }
                .onSuccess { text = ""; files.clear(); picked.clear(); list.scrollToItem(0) }
                .onFailure { Store.toast.tryEmit(it.message ?: "没发出去") }
            sending = false
        }
    }

    // 自己刚说的那句（按住说话发出去的不经过 send）：不管翻到哪，都滚到最下面让人看见
    val mine = d.log.lastOrNull()?.takeIf { it.o.b("_local") }
    LaunchedEffect(mine) { if (mine != null) list.scrollToItem(0) }
    // 新内容来了滚到最下面（列表是倒着排的，第 0 项在最下面）
    LaunchedEffect(d.log.size, d.progress?.text?.length) {
        if (list.firstVisibleItemIndex <= 1) list.animateScrollToItem(0)
    }

    // 模型 · 思考 · 权限：一个小标，点开一起改
    val runLabel = if (d.draft) listOfNotNull(
        if (base != "claude") im.ccim.app.baseName(base) else null,
        modelName(model.ifBlank { opts.defModel }, opts.models),
        effort.ifBlank { opts.defEffort } ?: "默认思考",
        if (base == "claude") permName(perm) else null,
    ).joinToString(" · ") else listOfNotNull(
        modelName(d.model ?: opts.defModel, opts.models),
        d.effort ?: opts.defEffort ?: "默认思考",
        if (d.permOk) permName(d.perm) else null,
    ).joinToString(" · ")
    val runChip: @Composable () -> Unit = { RunChip(runBase, runLabel) { pick = "run" } }

    val input: @Composable (Boolean) -> Unit = { hero ->
        InputBar(
            text = text, onText = { text = it }, files = files, busy = d.busy, sending = sending, machine = if (d.draft) machine else d.machine,
            agents = agents.filter { it.id != d.agent && it !in picked }, hero = hero, tools = if (hero) runChip else null,
            picked = picked, onPickAgent = { if (it !in picked) picked.add(it) }, onUnpick = { picked.remove(it) },
            top = if (d.draft) ({ DirChip(dir) { pick = "dir" } }) else null,
            onAt = if (agents.any { it.id != d.agent }) ({ pick = "agent" }) else null,
            talkTo = if (d.draft) null else TalkTo(false, d.id, if (desk) Desk.TITLE else d.agentName ?: "这个对话", agent?.avatar, d.machine),
            onPickMedia = { pickMedia.launch(PickVisualMediaRequest(ActivityResultContracts.PickVisualMedia.ImageAndVideo)) },
            onPickFile = { pickFile.launch(arrayOf("*/*")) },
            onRemove = { files.remove(it) },
            onSend = ::send,
            onStop = { scope.launch { runCatching { Store.stop(d.id, d.machine) }.onFailure { Store.toast.tryEmit(it.message ?: "没停下来") } } },
        )
    }

    Column(Modifier.fillMaxSize().dotted().imePadding()) {
        // 顶栏
        Row(
            Modifier.fillMaxWidth().background(C.paper.copy(alpha = 0.96f)).statusBarsPadding().padding(start = 6.dp, end = 6.dp, top = 4.dp, bottom = 10.dp),
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Box(Modifier.size(42.dp).clip(CircleShape).tap(onBack), contentAlignment = Alignment.Center) { I(Ic.back) }
            if (d.draft) {
                Spacer(Modifier.weight(1f))
                MachineChip(machine) { pick = "machine" }
                Spacer(Modifier.width(8.dp))
            } else {
                Avatar(agent?.avatar, 36.dp, 11.dp)
                Column(Modifier.weight(1f).padding(start = 10.dp)) {
                    Text(d.title, fontSize = 16.sp, fontWeight = FontWeight.ExtraBold, maxLines = 1, overflow = TextOverflow.Ellipsis, color = C.ink)
                    Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        if (!desk) Text(d.agentName ?: im.ccim.app.baseName(d.base), fontSize = 12.5.sp, color = C.mute, fontWeight = FontWeight.SemiBold, maxLines = 1)
                        if (d.busy) BusyChip("在干活")
                    }
                }
                Box {
                    Box(Modifier.size(42.dp).clip(CircleShape).tap { menu = true }, contentAlignment = Alignment.Center) { I(Ic.more) }
                    DropdownMenu(menu, { menu = false }, containerColor = Color.White, shape = RoundedCornerShape(16.dp)) {
                        DropdownMenuItem({ Text("刷新") }, { menu = false; Store.reloadChat() })
                        DropdownMenuItem({ Text("在浏览器打开完整版") }, {
                            menu = false
                            runCatching { ctx.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(Api.server + "/#/chats/" + Api.enc(d.id)))) }
                        })
                    }
                }
            }
        }

        if (d.draft) {
            // 新对话：鲸鱼、问候语、输入框，下面「接着做」列最近的对话。整组在可用高度里上下居中：
            // 对话多时自然铺满，只有一两条或没有时也不会上空下空；底部垫一条浪花。键盘弹出时只留问候语和输入框
            androidx.compose.foundation.layout.BoxWithConstraints(Modifier.weight(1f).fillMaxWidth()) {
                val roomy = maxHeight > 600.dp
                val h = maxHeight
                val tasks by Store.tasks.collectAsState()
                val chats by Store.chats.collectAsState()
                val recent = if (!roomy) emptyList() else (tasks.busy + tasks.waiting + chats).distinctBy { it.id }.filter { !it.hidden }.take(4)
                if (roomy) androidx.compose.foundation.Image(androidx.compose.ui.res.painterResource(im.ccim.app.R.drawable.newchat_waves), null,
                    Modifier.align(Alignment.BottomCenter).fillMaxWidth(), contentScale = ContentScale.FillWidth)
                Column(Modifier.fillMaxSize().verticalScroll(rememberScrollState())) {
                    Column(
                        Modifier.fillMaxWidth().heightIn(min = h).padding(bottom = if (roomy) 28.dp else 8.dp),
                        horizontalAlignment = Alignment.CenterHorizontally, verticalArrangement = Arrangement.spacedBy(14.dp, Alignment.CenterVertically),
                    ) {
                        if (roomy) androidx.compose.foundation.Image(androidx.compose.ui.res.painterResource(im.ccim.app.R.drawable.newchat_whale), null,
                            Modifier.width(112.dp))
                        Text("想让它做什么？", fontSize = 27.sp, fontWeight = FontWeight.Black, color = C.ink, letterSpacing = (-0.5).sp)
                        Box(Modifier.fillMaxWidth()) { input(true) }
                        if (recent.isNotEmpty()) {
                            Text("接着做", Modifier.fillMaxWidth().padding(start = 18.dp, top = 4.dp), fontSize = 13.sp, fontWeight = FontWeight.Bold, color = C.mute)
                            Card(Modifier.padding(horizontal = 10.dp)) {
                                recent.forEachIndexed { i, r -> ChatRowItem(r, i == 0, busyChip = false) { Store.openFromDraft(r.id, r.machine) } }
                            }
                        }
                    }
                }
            }
        } else {
            androidx.compose.material3.HorizontalDivider(color = Color(0xFFE3DFD7))
            // 消息（倒着排：最新的在最下面，键盘弹出时不跳）
            val items = d.log.asReversed()
            LazyColumn(
                Modifier.weight(1f).fillMaxWidth(), state = list, reverseLayout = true,
                contentPadding = PaddingValues(horizontal = 16.dp, vertical = 14.dp),
                verticalArrangement = Arrangement.spacedBy(14.dp, Alignment.Bottom),
            ) {
                if (d.busy || d.progress != null) item("progress") { ProgressView(d.progress, d.busy) }
                items(items.size, key = { i -> items[i].id?.let { "${items[i].type}:$it" } ?: "i${items.size - i}" }) { i ->
                    EntryView(items[i], d, last = i == 0)
                }
                if (d.log.isEmpty() && !d.busy) item("empty") {
                    Text("说点什么，${d.agentName ?: im.ccim.app.baseName(d.base)} 就开始干活", Modifier.fillMaxWidth().padding(top = 40.dp),
                        color = C.mute, fontSize = 14.sp, textAlign = TextAlign.Center)
                }
            }
            OpeningBar()
            TalkCard(Modifier.padding(horizontal = 10.dp, vertical = 6.dp), showDesk = false, chat = d.id)
            Row(Modifier.fillMaxWidth().padding(start = 16.dp, end = 16.dp, top = 4.dp)) { runChip() }
            input(false)
        }
    }

    viewing.collectAsState().value?.let { v -> ImageViewer(v) { viewing.value = null } }
    DisposableEffect(Unit) { onDispose { viewing.value = null } }

    when (pick) {
        "run" -> if (d.draft) RunSheet(
            bases = Store.basesOf(machine), base = base, onBase = { base = it; model = ""; effort = ""; if (it != "claude") perm = null },
            opts = opts, model = model, effort = effort, perm = perm, permShown = base == "claude", permOnce = null,
            onModel = { model = it; if (effort.isNotBlank() && effort !in Store.runOpts(base, machine).efforts) effort = "" },
            onEffort = { effort = it }, onPerm = { perm = it }, onPermOnce = {}, onDismiss = { pick = null },
        ) else RunSheet(
            bases = emptyList(), base = null, onBase = null,
            opts = opts, model = if (d.modelCustom) d.model ?: "" else "", effort = if (d.effortCustom) d.effort ?: "" else "",
            perm = d.perm, permShown = d.permOk, permOnce = if (d.perm != null) d.permOnce else null,
            onModel = { v -> scope.launch { runCatching { Store.setChat("model", v.ifBlank { null }) }.onSuccess { Store.toast.tryEmit("下一条消息开始换模型") }.onFailure { Store.toast.tryEmit(it.message ?: "没改成") } } },
            onEffort = { v -> scope.launch { runCatching { Store.setChat("effort", v.ifBlank { null }) }.onSuccess { Store.toast.tryEmit("下一条消息开始换思考深度") }.onFailure { Store.toast.tryEmit(it.message ?: "没改成") } } },
            onPerm = { v -> scope.launch { runCatching { Store.setChat("perm", v) }.onFailure { Store.toast.tryEmit(it.message ?: "没改成") } } },
            onPermOnce = { v -> scope.launch { runCatching { Store.setChat("perm_once", v) }.onFailure { Store.toast.tryEmit(it.message ?: "没改成") } } },
            onDismiss = { pick = null },
        )
        "machine" -> MachineSheet(machine, { pick = null }) {
            if (it != machine) files.map { f -> f.uri }.let { us -> files.clear(); machine = it; addFiles(us) }   // 附件传到新选的那台
            Store.useMachine(it); dir = ""; model = ""; effort = ""; if (base !in Store.basesOf(it)) base = "claude"; pick = null }
        "dir" -> DirSheet(machine, dir, { pick = null }) { dir = it; pick = null }
        "agent" -> AgentSheet(agents.filter { it.id != d.agent }, { pick = null }) { a ->
            if (a !in picked) picked.add(a)
            pick = null
        }
    }
}

@Composable
private fun ProgressView(p: Progress?, busy: Boolean) {
    Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
        val live = p?.text?.takeIf { it.isNotBlank() } ?: (p?.saidZh ?: p?.said)?.takeIf { it.isNotBlank() }
        live?.let { Md(it, faint = true) }
        if (busy) Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            CircularProgressIndicator(Modifier.size(13.dp), color = C.mute, strokeWidth = 1.8.dp, trackColor = C.track)
            Text(nowDoing(p?.steps?.lastOrNull()), Modifier.weight(1f, fill = false), fontSize = 13.sp, color = C.mute,
                maxLines = 1, overflow = TextOverflow.Ellipsis, fontWeight = FontWeight.SemiBold)
            val n = p?.steps?.size ?: 0
            if (n > 1) Text("· 第 $n 步", fontSize = 13.sp, color = C.faint, maxLines = 1)
        }
    }
}

/** 「运行：xxx」→「正在运行：xxx」，没有步骤时是「思考中」（和网页一样）。 */
private fun nowDoing(step: String?): String =
    step?.takeIf { it.isNotBlank() }?.let { "正在" + it.replace(Regex("^(运行|读|改|搜索|查找|写)[：:]?\\s*")) { m -> m.groupValues[1] + "：" } } ?: "思考中"

@Composable
private fun Md(text: String, faint: Boolean = false) {
    val color = if (faint) C.mute else C.ink
    val body = TextStyle(fontSize = 15.sp, lineHeight = 24.sp, color = color)
    // 标题只比正文大一点、加粗（库默认的一级标题有 30 多号，手机上一个标题占半屏）
    fun head(size: Double) = body.copy(fontSize = size.sp, lineHeight = (size + 9).sp, fontWeight = FontWeight.ExtraBold)
    val typo = markdownTypography(
        h1 = head(18.0), h2 = head(17.0), h3 = head(16.0), h4 = head(15.0), h5 = head(15.0), h6 = head(15.0),
        text = body, paragraph = body, ordered = body, bullet = body, list = body,
        quote = body.copy(color = C.mute),
        code = TextStyle(fontFamily = FontFamily.Monospace, fontSize = 12.5.sp, lineHeight = 19.sp, color = C.ink),
        inlineCode = body.copy(fontFamily = FontFamily.Monospace, fontSize = 13.sp),
        table = body.copy(fontSize = 13.5.sp, lineHeight = 21.sp),
    )
    val colors = markdownColor(text = color, codeBackground = C.soft, inlineCodeBackground = Color(0xFFEFECE6), dividerColor = C.line, tableBackground = Color.White)
    SelectionContainer { Markdown(text, colors = colors, typography = typo, modifier = Modifier.fillMaxWidth()) }
}

@Composable
private fun EntryView(e: Entry, d: ChatDetail, last: Boolean) {
    val ctx = LocalContext.current
    val scope = rememberCoroutineScope()
    when (e.type) {
        "user" -> Column(Modifier.fillMaxWidth(), horizontalAlignment = Alignment.End, verticalArrangement = Arrangement.spacedBy(6.dp)) {
            val fs = e.o.a("files").mapNotNull { it as? JsonObject }
            for (f in fs) {
                val name = f.s("name") ?: ""
                val path = f.s("path")
                if (path != null && Files.isImage(name)) RemoteImage(d, path)
                else FileChip(name, f.d("size")?.toLong()) { if (path != null) openFile(ctx, scope, d, path, name) }
            }
            if (e.text.isNotBlank()) SelectionContainer {
                Text(
                    e.text, Modifier.widthIn(max = 300.dp).clip(RoundedCornerShape(20.dp, 20.dp, 6.dp, 20.dp)).background(C.ink)
                        .padding(horizontal = 14.dp, vertical = 10.dp),
                    color = Color.White, fontSize = 15.sp, lineHeight = 23.sp,
                )
            }
            if (e.o.has("_local")) Text("正在发送", fontSize = 11.5.sp, color = C.faint)
        }
        "answer" -> Column(verticalArrangement = Arrangement.spacedBy(6.dp)) {
            val steps = e.o.a("steps").mapNotNull { it.str() }
            if (steps.isNotEmpty()) Steps(steps)
            if (e.text.isNotBlank()) Md(e.text)
            when (e.o.s("state")) {
                "stopped" -> Note("已停止")
                "error" -> Note("出错了")
            }
        }
        "note" -> Note(e.text)
        "card" -> CardView(e, d)
        "secret" -> SecretView(e, d)
        "mention" -> Column(
            Modifier.fillMaxWidth().clip(RoundedCornerShape(16.dp)).background(Color.White).padding(12.dp),
            verticalArrangement = Arrangement.spacedBy(6.dp),
        ) {
            val ag = Store.agentOf(e.o.s("agent"))
            Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                Avatar(ag?.avatar, 24.dp, 8.dp)
                Text(ag?.name ?: "Agent", fontWeight = FontWeight.Bold, fontSize = 14.sp)
                if (e.o.s("state") == "queued") BusyChip("在干活")
            }
            if (e.text.isNotBlank()) Md(e.text)
        }
        "file" -> {
            val name = e.o.s("name") ?: ""
            val path = e.o.s("path") ?: return
            if (Files.isImage(name)) RemoteImage(d, path) else FileChip(name, e.o.d("size")?.toLong()) { openFile(ctx, scope, d, path, name) }
        }
        "chatlog" -> Column(
            Modifier.fillMaxWidth().clip(RoundedCornerShape(16.dp)).background(Color.White).padding(12.dp),
            verticalArrangement = Arrangement.spacedBy(4.dp),
        ) {
            Text(e.o.s("title") ?: "聊天记录", fontWeight = FontWeight.Bold, fontSize = 14.sp)
            e.o.a("items").mapNotNull { it as? JsonObject }.take(8).forEach {
                Text("${it.s("name") ?: ""}：${it.s("text") ?: ""}", fontSize = 13.5.sp, color = C.mute, maxLines = 2, overflow = TextOverflow.Ellipsis)
            }
        }
        "work" -> Box(Modifier.fillMaxWidth().clip(RoundedCornerShape(18.dp)).background(Color.White)) { WorkRow(e, null, d.machine) }
        "choices" -> if (d.log.lastOrNull { it.type == "user" || it.type == "choices" } === e) Column(Modifier.fillMaxWidth().clip(RoundedCornerShape(18.dp)).background(Color.White).padding(vertical = 4.dp)) {
            ChoiceRows(e) { item -> scope.launch { runCatching { Desk.pick(d.id, d.machine, item) }.onFailure { Store.toast.tryEmit(it.message ?: "没发出去") } } }
        }
        "app" -> Note("打开了应用「${e.o.s("name") ?: ""}」")
    }
}

/** 正在打开的文件：名字和进度（0～1，不知道总大小时是 -1），输入框上面显示一条。 */
private val opening = kotlinx.coroutines.flow.MutableStateFlow<Pair<String, Float>?>(null)
/** 在看的图片。 */
private data class Viewing(val d: ChatDetail, val path: String, val name: String)
private val viewing = kotlinx.coroutines.flow.MutableStateFlow<Viewing?>(null)

private fun openFile(ctx: android.content.Context, scope: kotlinx.coroutines.CoroutineScope, d: ChatDetail, path: String, name: String) {
    opening.value = name to -1f
    scope.launch {
        runCatching { Files.open(ctx, d.id, path, name, d.machine) { got, total -> opening.value = name to (if (total > 0) got.toFloat() / total else -1f) } }
            // 下载中途离开了对话页：协程被取消，不算打不开
            .onFailure { if (it !is kotlinx.coroutines.CancellationException) Store.toast.tryEmit(it.message ?: "打不开") }
        opening.value = null
    }
}

/** 打开文件时输入框上面的一条：名字 + 进度条。 */
@Composable
private fun OpeningBar() {
    val o by opening.collectAsState()
    val (name, p) = o ?: return
    Row(
        Modifier.fillMaxWidth().padding(start = 16.dp, end = 16.dp, top = 6.dp).clip(RoundedCornerShape(14.dp)).background(Color.White)
            .padding(horizontal = 12.dp, vertical = 9.dp),
        verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(10.dp),
    ) {
        if (p < 0) CircularProgressIndicator(Modifier.size(14.dp), color = C.mute, strokeWidth = 1.8.dp, trackColor = C.track)
        else CircularProgressIndicator({ p }, Modifier.size(14.dp), color = C.ink, strokeWidth = 1.8.dp, trackColor = C.track)
        Text("正在打开 $name", Modifier.weight(1f), fontSize = 13.sp, color = C.ink, maxLines = 1, overflow = TextOverflow.Ellipsis)
        if (p >= 0) Text("${(p * 100).toInt()}%", fontSize = 12.5.sp, color = C.mute)
    }
}

/** 全屏看图：用对话里已经显示过的那份（Coil 缓存），双指缩放、双击放大，右上角存相册或用别的 App 打开。 */
@Composable
private fun ImageViewer(v: Viewing, onClose: () -> Unit) {
    val ctx = LocalContext.current
    val scope = rememberCoroutineScope()
    var scale by remember { mutableStateOf(1f) }
    var offset by remember { mutableStateOf(androidx.compose.ui.geometry.Offset.Zero) }
    var menu by remember { mutableStateOf(false) }
    androidx.compose.ui.window.Dialog(onClose, androidx.compose.ui.window.DialogProperties(usePlatformDefaultWidth = false, decorFitsSystemWindows = false)) {
        Box(Modifier.fillMaxSize().background(Color.Black)) {
            AsyncImage(
                Api.fileUrl(v.d.id, v.path, v.d.machine), null,
                Modifier.fillMaxSize()
                    .pointerInput(Unit) {
                        detectTapGestures(
                            onDoubleTap = { if (scale > 1f) { scale = 1f; offset = androidx.compose.ui.geometry.Offset.Zero } else scale = 2.5f },
                            onTap = { if (scale == 1f) onClose() },
                        )
                    }
                    .pointerInput(Unit) {
                        detectTransformGestures { _, pan, zoom, _ ->
                            scale = (scale * zoom).coerceIn(1f, 6f)
                            offset = if (scale == 1f) androidx.compose.ui.geometry.Offset.Zero else offset + pan
                        }
                    }
                    .graphicsLayer(scaleX = scale, scaleY = scale, translationX = offset.x, translationY = offset.y),
                contentScale = ContentScale.Fit,
            )
            Row(Modifier.fillMaxWidth().statusBarsPadding().padding(horizontal = 8.dp, vertical = 6.dp), verticalAlignment = Alignment.CenterVertically) {
                Box(Modifier.size(44.dp).clip(CircleShape).background(Color(0x66000000)).tap(onClose), contentAlignment = Alignment.Center) { I(Ic.close, 20.dp, Color.White) }
                Spacer(Modifier.weight(1f))
                Box {
                    Box(Modifier.size(44.dp).clip(CircleShape).background(Color(0x66000000)).tap { menu = true }, contentAlignment = Alignment.Center) { I(Ic.more, 20.dp, Color.White) }
                    DropdownMenu(menu, { menu = false }, containerColor = Color.White, shape = RoundedCornerShape(16.dp)) {
                        DropdownMenuItem({ Text("存到相册") }, {
                            menu = false
                            scope.launch {
                                runCatching { Files.saveImage(ctx, v.d.id, v.path, v.name, v.d.machine) }
                                    .onSuccess { Store.toast.tryEmit("已存到相册") }
                                    .onFailure { if (it !is kotlinx.coroutines.CancellationException) Store.toast.tryEmit(it.message ?: "没存成") }
                            }
                        })
                        DropdownMenuItem({ Text("用其他应用打开") }, { menu = false; onClose(); openFile(ctx, scope, v.d, v.path, v.name) })
                    }
                }
            }
        }
    }
}

@Composable
private fun Note(text: String) {
    Text(text, Modifier.fillMaxWidth(), color = C.mute, fontSize = 13.sp, textAlign = TextAlign.Center)
}

@Composable
private fun Steps(steps: List<String>) {
    var open by remember { mutableStateOf(false) }
    Column {
        Row(Modifier.plainTap { open = !open }, verticalAlignment = Alignment.CenterVertically) {
            Text("做了 ${steps.size} 步", fontSize = 13.sp, color = C.mute, fontWeight = FontWeight.SemiBold)
            I(if (open) Ic.down else Ic.chevron, 14.dp, C.mute)
        }
        if (open) Column(Modifier.padding(top = 4.dp, start = 2.dp), verticalArrangement = Arrangement.spacedBy(2.dp)) {
            steps.forEach { Text(it, fontSize = 12.5.sp, color = C.mute, maxLines = 2, overflow = TextOverflow.Ellipsis) }
        }
    }
}

@Composable
private fun RemoteImage(d: ChatDetail, path: String) {
    val ctx = LocalContext.current
    val scope = rememberCoroutineScope()
    AsyncImage(
        Api.fileUrl(d.id, path, d.machine), null,
        Modifier.widthIn(max = 260.dp).heightIn(max = 320.dp).clip(RoundedCornerShape(16.dp)).background(C.track)
            .tap { viewing.value = Viewing(d, path, path.substringAfterLast('/')) },
        contentScale = ContentScale.Fit,
    )
}

@Composable
private fun FileChip(name: String, size: Long?, onClick: () -> Unit) {
    Row(
        Modifier.widthIn(max = 300.dp).clip(RoundedCornerShape(14.dp)).background(Color.White).tap(onClick).padding(horizontal = 12.dp, vertical = 10.dp),
        verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(10.dp),
    ) {
        I(Ic.file, 20.dp, C.mute)
        Column {
            Text(name, fontSize = 14.sp, fontWeight = FontWeight.Bold, maxLines = 1, overflow = TextOverflow.Ellipsis)
            size?.let { Text(Files.size(it), fontSize = 12.sp, color = C.mute) }
        }
    }
}

@Composable
private fun CardView(e: Entry, d: ChatDetail) {
    val scope = rememberCoroutineScope()
    var doing by remember { mutableStateOf(false) }
    val pending = e.o.a("buttons").isNotEmpty()
    val shape = RoundedCornerShape(20.dp)
    Column(
        Modifier.fillMaxWidth().clip(shape).background(Color.White)
            .then(if (pending) Modifier.border(1.5.dp, C.ink, shape) else Modifier)
            .padding(start = 14.dp, end = 14.dp, top = 14.dp, bottom = 12.dp),
        verticalArrangement = Arrangement.spacedBy(9.dp),
    ) {
        Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(7.dp)) {
            if (pending) Box(Modifier.size(14.dp).clip(CircleShape).background(Color(0xFFFFF2BF)), contentAlignment = Alignment.Center) {
                Box(Modifier.size(8.dp).clip(CircleShape).background(C.yellow))
            }
            Text(e.o.s("title") ?: "", fontWeight = FontWeight.ExtraBold, fontSize = 14.5.sp)
        }
        val body = e.o.s("body") ?: ""
        val (label, cmd) = splitCommand(body)
        if (cmd != null) {
            if (label.isNotBlank()) Text(label, fontSize = 14.sp, color = C.ink)
            CodeLine(cmd)
        } else if (body.isNotBlank()) Md(body)
        if (pending) {
            if (doing) Text("正在处理", color = C.mute, fontSize = 13.sp)
            else CardButtons(e) { value ->
                doing = true
                scope.launch {
                    runCatching { Store.action(d.id, e, value, d.machine) }
                        .onSuccess { t -> t?.let { Store.toast.tryEmit(it) }; Store.reloadChat() }
                        .onFailure { Store.toast.tryEmit(it.message ?: "没处理成功") }
                    doing = false
                }
            }
        }
    }
}

@Composable
private fun SecretView(e: Entry, d: ChatDetail) {
    val scope = rememberCoroutineScope()
    val pending = e.o.s("state") == "pending"
    Column(
        Modifier.fillMaxWidth().clip(RoundedCornerShape(20.dp)).background(Color.White).padding(14.dp),
        verticalArrangement = Arrangement.spacedBy(9.dp),
    ) {
        Text("需要电脑的管理员权限", fontWeight = FontWeight.ExtraBold, fontSize = 14.5.sp)
        e.o.s("reason")?.let { Text(it, fontSize = 14.sp) }
        e.o.s("command")?.let { CodeLine(it) }
        if (pending) PillButton("在电脑上弹出授权窗口", dark = true, modifier = Modifier.fillMaxWidth()) {
            scope.launch {
                runCatching { Store.secretRun(d.id, e.id ?: "", d.machine) }
                    .onSuccess { Store.toast.tryEmit("已在电脑上弹出，输入开机密码后继续") }
                    .onFailure { Store.toast.tryEmit(it.message ?: "没弹出来") }
            }
        }
    }
}

@Composable
private fun InputBar(
    text: String, onText: (String) -> Unit, files: List<Pending>, busy: Boolean, sending: Boolean, machine: String?,
    agents: List<Agent>, hero: Boolean = false, tools: (@Composable () -> Unit)? = null,
    top: (@Composable () -> Unit)? = null, onAt: (() -> Unit)? = null,
    picked: List<Agent> = emptyList(), onPickAgent: (Agent) -> Unit = {}, onUnpick: (Agent) -> Unit = {},
    talkTo: TalkTo? = null,
    onPickMedia: () -> Unit, onPickFile: () -> Unit, onRemove: (Pending) -> Unit, onSend: () -> Unit, onStop: () -> Unit,
) {
    var talk by remember { mutableStateOf(Prefs.talk) }
    val ctx = LocalContext.current
    val scope = rememberCoroutineScope()
    var attach by remember { mutableStateOf(false) }
    var recording by remember { mutableStateOf(false) }
    var cancelling by remember { mutableStateOf(false) }
    var converting by remember { mutableStateOf(false) }
    val voice = remember { Voice(ctx) }
    val askMic = rememberLauncherForActivityResult(ActivityResultContracts.RequestPermission()) {
        if (it) Store.toast.tryEmit("按住说话，松开转成文字")
    }

    Column(Modifier.fillMaxWidth().navigationBarsPadding().padding(start = 10.dp, end = 10.dp, bottom = 10.dp, top = 6.dp)) {
        if (recording || converting) {
            Text(
                when { converting -> "正在转成文字"; cancelling -> "松开取消"; else -> "松开转成文字，上滑取消" },
                Modifier.fillMaxWidth().padding(bottom = 8.dp), textAlign = TextAlign.Center,
                color = if (cancelling) C.red else C.ink, fontSize = 13.5.sp, fontWeight = FontWeight.Bold,
            )
        }
        Column(Modifier.fillMaxWidth().shadow(12.dp, RoundedCornerShape(26.dp), ambientColor = Color(0x22503C1E), spotColor = Color(0x22503C1E))
            .clip(RoundedCornerShape(26.dp)).background(Color.White).padding(8.dp)) {
            // 打了 @：列出对得上的 Agent，点一下补全名字，发出去就叫上它（和网页一样）
            val at = Regex("(^|\\s)@([^\\s@]*)$").find(text)
            val hits = at?.let { m -> val q = m.groupValues[2]; agents.filter { q.isEmpty() || it.name.contains(q, ignoreCase = true) }.take(5) } ?: emptyList()
            if (hits.isNotEmpty()) Column(Modifier.padding(bottom = 6.dp)) {
                hits.forEach { a ->
                    Row(
                        Modifier.fillMaxWidth().clip(RoundedCornerShape(14.dp)).tap {
                            onText(text.substring(0, at!!.range.first + at.groupValues[1].length))
                            onPickAgent(a)
                        }.padding(horizontal = 8.dp, vertical = 7.dp),
                        verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(10.dp),
                    ) {
                        Avatar(a.avatar, 30.dp, 10.dp)
                        Column(Modifier.weight(1f)) {
                            Text(a.name, fontSize = 14.5.sp, fontWeight = FontWeight.Bold, color = C.ink, maxLines = 1)
                            a.role?.takeIf { it.isNotBlank() }?.let { Text(it, fontSize = 12.sp, color = C.mute, maxLines = 1, overflow = TextOverflow.Ellipsis) }
                        }
                    }
                }
            }
            val pickedRow: @Composable () -> Unit = {
            // @ 到的 Agent：头像 + 名字，点叉去掉
            if (picked.isNotEmpty()) LazyRow(Modifier.padding(start = 4.dp, end = 4.dp, top = 2.dp, bottom = 6.dp), horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                items(picked, key = { it.id }) { a ->
                    Row(
                        Modifier.clip(RoundedCornerShape(999.dp)).background(C.soft).padding(start = 3.dp, end = 4.dp, top = 3.dp, bottom = 3.dp),
                        verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(6.dp),
                    ) {
                        Avatar(a.avatar, 22.dp, 11.dp)
                        Text(a.name, Modifier.widthIn(max = 140.dp), fontSize = 13.sp, fontWeight = FontWeight.Bold, color = C.ink, maxLines = 1, overflow = TextOverflow.Ellipsis)
                        Box(Modifier.size(20.dp).clip(CircleShape).tap { onUnpick(a) }, contentAlignment = Alignment.Center) { I(Ic.close, 12.dp, C.mute) }
                    }
                }
            }
            }
            if (!hero) pickedRow()
            if (files.isNotEmpty()) LazyRow(Modifier.padding(start = 4.dp, end = 4.dp, bottom = 8.dp), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                items(files, key = { it.uri.toString() }) { p ->
                    Row(
                        Modifier.clip(RoundedCornerShape(12.dp)).background(C.soft).padding(start = 8.dp, end = 4.dp, top = 6.dp, bottom = 6.dp),
                        verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(6.dp),
                    ) {
                        if (p.image) AsyncImage(p.uri, null, Modifier.size(28.dp).clip(RoundedCornerShape(7.dp)), contentScale = ContentScale.Crop)
                        else I(Ic.file, 18.dp, C.mute)
                        Column {
                            Text(p.name, Modifier.widthIn(max = 120.dp), fontSize = 12.5.sp, fontWeight = FontWeight.SemiBold, maxLines = 1, overflow = TextOverflow.Ellipsis)
                            Text(p.error ?: if (p.file == null) "上传中" else "已上传", fontSize = 11.sp, color = if (p.error != null) C.red else C.mute)
                        }
                        Box(Modifier.size(24.dp).clip(CircleShape).tap { onRemove(p) }, contentAlignment = Alignment.Center) { I(Ic.close, 14.dp, C.mute) }
                    }
                }
            }
            val attachBtn: @Composable () -> Unit = {
                Box {
                    Box(Modifier.size(40.dp).clip(CircleShape).tap { attach = true }, contentAlignment = Alignment.Center) { I(Ic.plus, 22.dp, Color(0xFF55514A)) }
                    DropdownMenu(attach, { attach = false }, containerColor = Color.White, shape = RoundedCornerShape(16.dp)) {
                        DropdownMenuItem({ Text("图片和视频") }, { attach = false; onPickMedia() }, leadingIcon = { I(Ic.image, 20.dp, C.mute) })
                        DropdownMenuItem({ Text("文件") }, { attach = false; onPickFile() }, leadingIcon = { I(Ic.file, 20.dp, C.mute) })
                        if (onAt != null && !hero) DropdownMenuItem({ Text("@ Agent") }, { attach = false; onAt() },
                            leadingIcon = { Text("@", fontSize = 18.sp, fontWeight = FontWeight.Bold, color = C.mute) })
                    }
                }
            }
            val atBtn: @Composable () -> Unit = {
                if (onAt != null) Box(Modifier.size(40.dp).clip(CircleShape).tap(onAt), contentAlignment = Alignment.Center) {
                    Text("@", fontSize = 20.sp, fontWeight = FontWeight.SemiBold, color = Color(0xFF55514A))
                }
            }
            val field: @Composable (Modifier) -> Unit = { m ->
                BasicTextField(
                    text, onText, m,
                    textStyle = TextStyle(fontSize = if (hero) 16.5.sp else 15.5.sp, color = C.ink, lineHeight = if (hero) 24.sp else 22.sp), cursorBrush = SolidColor(C.ink),
                    decorationBox = { inner -> Box { if (text.isEmpty()) Text(if (hero) "说说要做的事" else "发消息", color = C.faint, fontSize = if (hero) 16.5.sp else 15.5.sp); inner() } },
                )
            }
            val micBtn: @Composable () -> Unit = {
                // 按住说话
                    Box(
                        Modifier.size(40.dp).clip(CircleShape).background(if (recording) C.yellow else Color.Transparent)
                            .pointerInput(machine) {
                                awaitEachGesture {
                                    val down = awaitFirstDown()
                                    if (!voice.granted()) { askMic.launch(Manifest.permission.RECORD_AUDIO); return@awaitEachGesture }
                                    if (converting || !voice.start()) return@awaitEachGesture
                                    recording = true; cancelling = false
                                    while (true) {
                                        val ev = awaitPointerEvent()
                                        val ch = ev.changes.firstOrNull { it.id == down.id } ?: break
                                        cancelling = down.position.y - ch.position.y > 80.dp.toPx()
                                        if (!ch.pressed) break
                                    }
                                    recording = false
                                    val pcm = voice.stop(cancel = cancelling)
                                    if (pcm == null && !cancelling && talkTo != null) { talk = true; Prefs.talk = true; return@awaitEachGesture }   // 点了一下：换成按住说话
                                    if (pcm == null) { if (!cancelling) Store.toast.tryEmit("没听清，再说一次"); return@awaitEachGesture }
                                    converting = true
                                    scope.launch {
                                        runCatching { Voice.toText(pcm, machine) }
                                            .onSuccess { t -> if (t.isBlank()) Store.toast.tryEmit("没听清，再说一次") else onText(if (text.isBlank()) t else "$text $t") }
                                            .onFailure { Store.toast.tryEmit(it.message ?: "没转成文字") }
                                        converting = false
                                    }
                                }
                            },
                        contentAlignment = Alignment.Center,
                    ) { I(Ic.mic, 22.dp, Color(0xFF55514A)) }
            }
            val sendBtn: @Composable () -> Unit = {
                val canSend = text.isNotBlank() || files.any { it.file != null }
                if (busy && !canSend) {
                    Box(Modifier.size(40.dp).clip(CircleShape).background(C.ink).tap(onStop), contentAlignment = Alignment.Center) {
                        Box(Modifier.size(12.dp).clip(RoundedCornerShape(3.dp)).background(Color.White))
                    }
                } else {
                    Box(
                        Modifier.size(40.dp).clip(CircleShape).background(if (canSend && !sending) C.ink else C.track).tap(onSend),
                        contentAlignment = Alignment.Center,
                    ) { I(Ic.up, 20.dp, if (canSend && !sending) Color.White else C.faint) }
                }
            }
            if (talk && talkTo != null && text.isBlank() && files.isEmpty() && picked.isEmpty()) Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(4.dp)) {
                attachBtn()
                TalkPill(talkTo, Modifier.weight(1f), 44.dp, 15.5f)
                if (busy) sendBtn()
                Box(Modifier.size(40.dp).clip(CircleShape).tap { talk = false; Prefs.talk = false }, contentAlignment = Alignment.Center) { I(Ic.keyboard, 23.dp, Color(0xFF55514A)) }
            } else if (hero) {
                top?.let { Box(Modifier.padding(start = 4.dp, top = 2.dp)) { it() } }
                pickedRow()
                field(Modifier.fillMaxWidth().padding(start = 10.dp, end = 10.dp, top = 6.dp, bottom = 4.dp).heightIn(min = 64.dp, max = 220.dp))
                Row(verticalAlignment = Alignment.CenterVertically) {
                    attachBtn()
                    atBtn()
                    Box(Modifier.weight(1f).padding(horizontal = 2.dp)) { tools?.invoke() }
                    micBtn(); sendBtn()
                }
            } else Row(verticalAlignment = Alignment.Bottom) {
                attachBtn()
                field(Modifier.weight(1f).padding(horizontal = 4.dp, vertical = 9.dp).heightIn(min = 22.dp, max = 140.dp))
                micBtn(); sendBtn()
            }
        }
    }
}
