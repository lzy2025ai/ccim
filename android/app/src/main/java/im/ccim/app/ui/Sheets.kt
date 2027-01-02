package im.ccim.app.ui

import android.content.Intent
import android.net.Uri
import android.os.PowerManager
import android.provider.Settings
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ColumnScope
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.navigationBarsPadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.ModalBottomSheet
import androidx.compose.material3.Text
import androidx.compose.material3.rememberModalBottomSheetState
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import im.ccim.app.Agent
import im.ccim.app.Api
import im.ccim.app.LiveService
import im.ccim.app.Prefs
import im.ccim.app.Store
import im.ccim.app.Toasts
import im.ccim.app.baseName
import im.ccim.app.phone.Peer
import kotlinx.coroutines.launch
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.widthIn
import androidx.compose.runtime.LaunchedEffect

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun Sheet(onDismiss: () -> Unit, scroll: Boolean = true, content: @Composable ColumnScope.() -> Unit) {
    ModalBottomSheet(
        onDismiss, sheetState = rememberModalBottomSheetState(skipPartiallyExpanded = true),
        containerColor = C.paper, shape = RoundedCornerShape(topStart = 28.dp, topEnd = 28.dp),
        dragHandle = { Box(Modifier.padding(top = 10.dp, bottom = 6.dp).size(40.dp, 4.5.dp).clip(RoundedCornerShape(9.dp)).background(Color(0xFFC9C4BA))) },
    ) {
        DisposableEffect(Unit) { Store.sheets.value++; onDispose { Store.sheets.value-- } }
        Box {
            // scroll 为 false：内容自己管滚动（比如顶上要固定住的列表），面板占大半屏
            Column(Modifier.fillMaxWidth().then(if (scroll) Modifier.verticalScroll(rememberScrollState()) else Modifier.fillMaxHeight(0.88f))
                .dotted().padding(start = 16.dp, end = 16.dp, bottom = 24.dp).navigationBarsPadding(),
                verticalArrangement = Arrangement.spacedBy(13.dp), content = content)
            Toasts(Modifier.align(Alignment.BottomCenter), inSheet = true)
        }
    }
}

@Composable
fun SheetTitle(text: String) = Text(text, Modifier.padding(start = 4.dp, top = 2.dp), fontSize = 21.sp, fontWeight = FontWeight.Black, color = C.ink)

@Composable
fun Label(text: String) = Text(text, Modifier.padding(start = 4.dp), fontSize = 13.sp, fontWeight = FontWeight.Bold, color = C.mute)

/** Agent 头像排一行：选中的加黑框。 */
@OptIn(ExperimentalLayoutApi::class)
@Composable
fun AgentGrid(agents: List<Agent>, selected: String?, temp: Boolean, onPick: (Agent?) -> Unit) {
    FlowRow(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(6.dp), verticalArrangement = Arrangement.spacedBy(12.dp), maxItemsInEachRow = 5) {
        for (a in agents) AgentCell(a.name, selected == a.id, { Avatar(a.avatar, 54.dp, 17.dp) }) { onPick(a) }
        AgentCell("临时对话", temp, {
            Box(Modifier.size(54.dp).clip(RoundedCornerShape(17.dp)).background(Color.White)
                .border(1.5.dp, C.faint, RoundedCornerShape(17.dp)), contentAlignment = Alignment.Center) { I(Ic.plus, 22.dp, Color(0xFF55514A)) }
        }) { onPick(null) }
    }
}

@Composable
private fun AgentCell(name: String, on: Boolean, icon: @Composable () -> Unit, onClick: () -> Unit) {
    Column(Modifier.width(62.dp).plainTap(onClick), horizontalAlignment = Alignment.CenterHorizontally, verticalArrangement = Arrangement.spacedBy(6.dp)) {
        Box(Modifier.size(60.dp).clip(RoundedCornerShape(19.dp)).then(if (on) Modifier.border(2.5.dp, C.ink, RoundedCornerShape(19.dp)) else Modifier),
            contentAlignment = Alignment.Center) { icon() }
        Text(name, fontSize = 12.5.sp, fontWeight = FontWeight.Bold, maxLines = 1, overflow = TextOverflow.Ellipsis, textAlign = TextAlign.Center, color = C.ink)
    }
}

/** 临时对话用哪个底座：自己画的选项列表，当前项打勾。 */
@Composable
fun BasePicker(bases: List<String>, selected: String, onPick: (String) -> Unit) {
    Card {
        bases.forEachIndexed { i, b ->
            if (i > 0) HorizontalDivider(Modifier.padding(horizontal = 16.dp), color = C.line)
            Row(Modifier.fillMaxWidth().tap { onPick(b) }.padding(horizontal = 16.dp, vertical = 13.dp), verticalAlignment = Alignment.CenterVertically) {
                BaseLogo(b, 20.dp)
                Spacer(Modifier.width(12.dp))
                Text(baseName(b), Modifier.weight(1f), fontSize = 15.sp, fontWeight = FontWeight.Bold, color = C.ink)
                if (b == selected) I(Ic.check, 18.dp)
            }
        }
    }
}

/** 最近用过的 Agent 排前面。 */
fun recentAgents(): List<Agent> {
    val order = Store.chats.value.mapNotNull { it.agent }.distinct()
    return Store.agents.value.sortedBy { a -> order.indexOf(a.id).let { if (it < 0) Int.MAX_VALUE else it } }
}

/** 底座图标（和网页同一套）。 */
@Composable
fun BaseLogo(base: String?, size: androidx.compose.ui.unit.Dp = 18.dp) {
    val ctx = LocalContext.current
    val id = remember(base) { ctx.resources.getIdentifier("base_" + (base ?: "claude"), "drawable", ctx.packageName) }
    if (id != 0) androidx.compose.foundation.Image(androidx.compose.ui.res.painterResource(id), null, Modifier.size(size))
    else I(Ic.bot, size, C.mute)
}

/** 电脑图标：笔记本、服务器、台式机。 */
fun machineIcon(m: im.ccim.app.Machine?): androidx.compose.ui.graphics.vector.ImageVector {
    val name = m?.name ?: ""
    return when {
        Regex("book|laptop|笔记本", RegexOption.IGNORE_CASE).containsMatchIn(name) -> Ic.laptop
        m?.os == "linux" || m?.os == null && Regex("ubuntu|debian|centos|linux|server|服务器", RegexOption.IGNORE_CASE).containsMatchIn(name) -> Ic.server
        else -> Ic.monitor
    }
}

/** 新对话右上角：在哪台电脑上（只有一台时不显示）。 */
@Composable
fun MachineChip(machine: String?, onClick: () -> Unit) {
    val machines by Store.machines.collectAsState()
    val home by Store.home.collectAsState()
    if (machines.size < 2) return
    val m = machines.firstOrNull { it.id == (machine ?: home) }
    val shape = RoundedCornerShape(999.dp)
    Row(
        Modifier.clip(shape).background(Color.White).border(1.dp, C.border, shape).tap(onClick).padding(start = 11.dp, end = 8.dp, top = 7.dp, bottom = 7.dp),
        verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(6.dp),
    ) {
        I(machineIcon(m), 17.dp, C.ink)
        Text(m?.name ?: "电脑", fontSize = 13.sp, fontWeight = FontWeight.Bold, color = C.ink, maxLines = 1, overflow = TextOverflow.Ellipsis,
            modifier = Modifier.widthIn(max = 150.dp))
        I(Ic.down, 14.dp, C.faint)
    }
}

/** 输入框左上角：工作目录。 */
@Composable
fun DirChip(dir: String, onClick: () -> Unit) {
    Row(
        Modifier.clip(RoundedCornerShape(999.dp)).tap(onClick).padding(start = 6.dp, end = 6.dp, top = 4.dp, bottom = 4.dp),
        verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(5.dp),
    ) {
        I(Ic.folder, 15.dp, if (dir.isBlank()) C.faint else C.ink)
        Text(if (dir.isBlank()) "工作目录" else dir.trimEnd('/').substringAfterLast('/').ifBlank { dir }, fontSize = 12.5.sp, fontWeight = FontWeight.Bold,
            color = if (dir.isBlank()) C.faint else C.ink, maxLines = 1, overflow = TextOverflow.Ellipsis, modifier = Modifier.widthIn(max = 200.dp))
        I(Ic.down, 12.dp, C.faint)
    }
}

/** 输入框里「模型 · 思考 · 权限」那个小标。 */
@Composable
fun RunChip(base: String?, label: String, onClick: () -> Unit) {
    val shape = RoundedCornerShape(999.dp)
    Row(
        Modifier.clip(shape).background(C.soft).tap(onClick).padding(start = 8.dp, end = 7.dp, top = 6.dp, bottom = 6.dp),
        verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(5.dp),
    ) {
        BaseLogo(base, 15.dp)
        Text(label, fontSize = 12.5.sp, fontWeight = FontWeight.Bold, color = Color(0xFF55514A), maxLines = 1, overflow = TextOverflow.Ellipsis,
            modifier = Modifier.weight(1f, fill = false))
        I(Ic.down, 13.dp, C.faint)
    }
}

/** 用哪个底座、模型、思考深度、权限：一页放下。底座、模型点进去选；思考深度、权限一排按钮直接切。model / effort 为空是跟随默认。 */
@OptIn(ExperimentalLayoutApi::class)
@Composable
fun RunSheet(
    bases: List<String>, base: String?, onBase: ((String) -> Unit)?,
    opts: im.ccim.app.RunOpts, model: String, effort: String,
    perm: String?, permShown: Boolean, permOnce: Boolean?,
    onModel: (String) -> Unit, onEffort: (String) -> Unit, onPerm: (String?) -> Unit, onPermOnce: (Boolean) -> Unit,
    onDismiss: () -> Unit,
) {
    var sub by remember { mutableStateOf<String?>(null) }   // base / model：点进去的那一层
    Sheet(onDismiss) {
        when (sub) {
            "base" -> {
                SubTitle("用哪个") { sub = null }
                Card {
                    bases.forEachIndexed { i, b ->
                        if (i > 0) HorizontalDivider(Modifier.padding(horizontal = 16.dp), color = C.line)
                        OptRow(baseName(b), b == base, lead = { BaseLogo(b, 20.dp) }) { onBase?.invoke(b); sub = null }
                    }
                }
            }
            "model" -> {
                SubTitle("模型") { sub = null }
                // 列表按新到旧排：前几个常用的先摆出来，其余收在「更多模型」里（当前选的不收）
                val common = opts.models.take(4)
                val rest = opts.models.drop(4)
                var more by remember { mutableStateOf(rest.any { it.first == model }) }
                Card {
                    OptRow("跟随默认", model.isBlank(), desc = opts.defModel?.let { im.ccim.app.modelName(it, opts.models) }) { onModel(""); sub = null }
                    (if (more) opts.models else common).forEach { (v, name) ->
                        HorizontalDivider(Modifier.padding(horizontal = 16.dp), color = C.line)
                        OptRow(name, model == v) { onModel(v); sub = null }
                    }
                    if (rest.isNotEmpty()) {
                        HorizontalDivider(Modifier.padding(horizontal = 16.dp), color = C.line)
                        Row(Modifier.fillMaxWidth().tap { more = !more }.padding(horizontal = 16.dp, vertical = 13.dp), verticalAlignment = Alignment.CenterVertically) {
                            Text(if (more) "收起" else "更多模型（${rest.size}）", Modifier.weight(1f), fontSize = 14.5.sp, fontWeight = FontWeight.Bold, color = C.mute)
                            I(if (more) Ic.chevUp else Ic.down, 16.dp, C.faint)
                        }
                    }
                }
            }
            else -> {
                Card {
                    var first = true
                    if (onBase != null && bases.size > 1) {
                        NavRow("用哪个", baseName(base), lead = { BaseLogo(base, 18.dp) }) { sub = "base" }
                        first = false
                    }
                    if (opts.models.isNotEmpty() || opts.defModel != null) {
                        if (!first) HorizontalDivider(Modifier.padding(horizontal = 16.dp), color = C.line)
                        NavRow("模型", if (model.isBlank()) "默认 · " + im.ccim.app.modelName(opts.defModel, opts.models) else im.ccim.app.modelName(model, opts.models)) { sub = "model" }
                    }
                }
                if (opts.efforts.isNotEmpty()) {
                    Label("思考深度")
                    FlowRow(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(8.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                        Seg("默认" + (opts.defEffort?.let { " $it" } ?: ""), effort.isBlank()) { onEffort("") }
                        opts.efforts.forEach { k -> Seg(k, effort == k) { onEffort(k) } }
                    }
                }
                if (permShown) {
                    Label("权限")
                    Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        im.ccim.app.PERMS.forEach { (v, name, _) -> Seg(name, perm == v, Modifier.weight(1f)) { onPerm(v) } }
                    }
                    Text(im.ccim.app.PERMS.firstOrNull { it.first == perm }?.third ?: "", Modifier.padding(start = 4.dp), fontSize = 12.5.sp, color = C.mute)
                    if (permOnce != null) Card {
                        Row(Modifier.fillMaxWidth().tap { onPermOnce(!permOnce) }.padding(horizontal = 16.dp, vertical = 12.dp), verticalAlignment = Alignment.CenterVertically) {
                            Text("这一轮做完切回自动", Modifier.weight(1f), fontSize = 15.sp, fontWeight = FontWeight.Bold)
                            Toggle(permOnce)
                        }
                    }
                }
            }
        }
        Spacer(Modifier.height(4.dp))
    }
}

@Composable
private fun SubTitle(text: String, onBack: () -> Unit) {
    Row(verticalAlignment = Alignment.CenterVertically) {
        Box(Modifier.size(38.dp).clip(RoundedCornerShape(19.dp)).tap(onBack), contentAlignment = Alignment.Center) { I(Ic.back, 20.dp) }
        Text(text, fontSize = 18.sp, fontWeight = FontWeight.Black, color = C.ink)
    }
}

@Composable
private fun NavRow(label: String, value: String, lead: (@Composable () -> Unit)? = null, onClick: () -> Unit) {
    Row(Modifier.fillMaxWidth().tap(onClick).padding(horizontal = 16.dp, vertical = 14.dp), verticalAlignment = Alignment.CenterVertically) {
        Text(label, fontSize = 15.sp, fontWeight = FontWeight.Bold, color = C.ink)
        Spacer(Modifier.width(12.dp))
        Spacer(Modifier.weight(1f))
        lead?.let { it(); Spacer(Modifier.width(7.dp)) }
        Text(value, Modifier.weight(1f, fill = false), fontSize = 14.5.sp, color = C.mute, maxLines = 1, overflow = TextOverflow.Ellipsis, textAlign = TextAlign.End)
        Spacer(Modifier.width(4.dp))
        I(Ic.chevron, 16.dp, C.faint)
    }
}

/** 一排按钮里的一个：选中的黑底白字。 */
@Composable
private fun Seg(text: String, on: Boolean, modifier: Modifier = Modifier, onClick: () -> Unit) {
    val shape = RoundedCornerShape(12.dp)
    Box(
        modifier.clip(shape).background(if (on) C.ink else Color.White).then(if (on) Modifier else Modifier.border(1.dp, C.border, shape))
            .tap(onClick).padding(horizontal = 14.dp, vertical = 10.dp),
        contentAlignment = Alignment.Center,
    ) { Text(text, fontSize = 14.sp, fontWeight = FontWeight.Bold, color = if (on) Color.White else C.ink, maxLines = 1) }
}

@Composable
fun MachineSheet(cur: String?, onDismiss: () -> Unit, onPick: (String?) -> Unit) {
    val machines by Store.machines.collectAsState()
    val home by Store.home.collectAsState()
    Sheet(onDismiss) {
        SheetTitle("在哪台电脑上")
        Card {
            machines.forEachIndexed { i, m ->
                if (i > 0) HorizontalDivider(Modifier.padding(horizontal = 16.dp), color = C.line)
                Row(Modifier.fillMaxWidth().then(if (m.online) Modifier.tap { onPick(m.id) } else Modifier).padding(horizontal = 16.dp, vertical = 13.dp),
                    verticalAlignment = Alignment.CenterVertically) {
                    I(machineIcon(m), 20.dp, if (m.online) C.ink else C.faint)
                    Spacer(Modifier.width(12.dp))
                    Column(Modifier.weight(1f)) {
                        Text(m.name, fontSize = 15.sp, fontWeight = FontWeight.Bold, color = if (m.online) C.ink else C.faint)
                        if (!m.online) Text("离线", fontSize = 12.5.sp, color = C.faint)
                    }
                    if (m.id == (cur ?: home)) I(Ic.check, 18.dp)
                }
            }
        }
    }
}

/** 工作目录：不选、最近用过，或者一层层点进去选。 */
@Composable
fun DirSheet(machine: String?, cur: String, onDismiss: () -> Unit, onPick: (String) -> Unit) {
    var recent by remember { mutableStateOf<List<Pair<String, String>>?>(null) }
    var browse by remember { mutableStateOf<Store.Dirs?>(null) }
    var loading by remember { mutableStateOf(false) }
    val scope = rememberCoroutineScope()
    LaunchedEffect(machine) { recent = runCatching { Store.recentDirs(machine) }.getOrElse { emptyList() } }
    fun go(path: String) {
        loading = true
        scope.launch {
            runCatching { Store.dirs(path, machine) }.onSuccess { browse = it }.onFailure { Store.toast.tryEmit(it.message ?: "打不开") }
            loading = false
        }
    }
    Sheet(onDismiss, scroll = browse == null) {
        val b = browse
        if (b == null) {
            SheetTitle("工作目录")
            Card {
                OptRow("不选", cur.isBlank()) { onPick("") }
                recent.orEmpty().forEach { (path, label) ->
                    HorizontalDivider(Modifier.padding(horizontal = 16.dp), color = C.line)
                    OptRow(label, cur == path) { onPick(path) }
                }
                HorizontalDivider(Modifier.padding(horizontal = 16.dp), color = C.line)
                Row(Modifier.fillMaxWidth().tap { go(cur.ifBlank { "~" }) }.padding(horizontal = 16.dp, vertical = 13.dp), verticalAlignment = Alignment.CenterVertically) {
                    I(Ic.folder, 18.dp, C.mute)
                    Spacer(Modifier.width(10.dp))
                    Text(if (loading) "正在打开" else "选其他文件夹", Modifier.weight(1f), fontSize = 15.sp, fontWeight = FontWeight.Bold)
                    I(Ic.chevron, 18.dp, C.faint)
                }
            }
        } else {
            val home = b.home?.trimEnd('/')
            val shown = if (home != null && (b.path == home || b.path.startsWith("$home/"))) "~" + b.path.removePrefix(home) else b.path
            Row(verticalAlignment = Alignment.CenterVertically) {
                Box(Modifier.size(38.dp).clip(RoundedCornerShape(19.dp)).tap { if (b.parent != null) go(b.parent) else browse = null }, contentAlignment = Alignment.Center) { I(Ic.back, 20.dp) }
                Text(shown, Modifier.weight(1f).padding(end = 10.dp), fontSize = 15.sp, fontWeight = FontWeight.ExtraBold, maxLines = 1, overflow = TextOverflow.StartEllipsis)
                PillButton("选这个文件夹", dark = true) { onPick(b.path) }
            }
            // 上面的路径和「选这个文件夹」固定，只有文件夹列表滚动
            Card(Modifier.weight(1f, fill = false)) {
                if (b.dirs.isEmpty()) Text("这里没有子文件夹", Modifier.padding(16.dp), color = C.mute, fontSize = 14.sp)
                androidx.compose.foundation.lazy.LazyColumn {
                    items(b.dirs.size, key = { b.path + "/" + b.dirs[it] }) { i ->
                        val n = b.dirs[i]
                        if (i > 0) HorizontalDivider(Modifier.padding(horizontal = 16.dp), color = C.line)
                        Row(Modifier.fillMaxWidth().tap { go(b.path.trimEnd('/') + "/" + n) }.padding(horizontal = 16.dp, vertical = 12.dp), verticalAlignment = Alignment.CenterVertically) {
                            I(Ic.folder, 18.dp, C.mute)
                            Spacer(Modifier.width(10.dp))
                            Text(n, Modifier.weight(1f), fontSize = 15.sp, fontWeight = FontWeight.SemiBold, maxLines = 1, overflow = TextOverflow.Ellipsis)
                            I(Ic.chevron, 16.dp, C.faint)
                        }
                    }
                }
            }
        }
    }
}

@Composable
private fun OptRow(text: String, on: Boolean, desc: String? = null, lead: (@Composable () -> Unit)? = null, onClick: () -> Unit) {
    Row(Modifier.fillMaxWidth().tap(onClick).padding(horizontal = 16.dp, vertical = if (desc != null) 10.dp else 13.dp), verticalAlignment = Alignment.CenterVertically) {
        lead?.let { it(); Spacer(Modifier.width(12.dp)) }
        Column(Modifier.weight(1f)) {
            Text(text, fontSize = 15.sp, fontWeight = FontWeight.Bold, maxLines = 1, overflow = TextOverflow.StartEllipsis, color = C.ink)
            desc?.takeIf { it.isNotBlank() }?.let { Text(it, fontSize = 12.5.sp, color = C.mute, maxLines = 1, overflow = TextOverflow.Ellipsis) }
        }
        if (on) I(Ic.check, 18.dp)
    }
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
fun AgentSheet(agents: List<Agent>, onDismiss: () -> Unit, onPick: (Agent) -> Unit) {
    val order = Store.chats.value.mapNotNull { it.agent }.distinct()
    val sorted = agents.sortedBy { a -> order.indexOf(a.id).let { if (it < 0) Int.MAX_VALUE else it } }
    Sheet(onDismiss) {
        SheetTitle("叫哪个 Agent")
        FlowRow(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(6.dp), verticalArrangement = Arrangement.spacedBy(12.dp), maxItemsInEachRow = 5) {
            for (a in sorted) AgentCell(a.name, false, { Avatar(a.avatar, 54.dp, 17.dp) }) { onPick(a) }
        }
    }
}

@Composable
fun AccountSheet(onDismiss: () -> Unit, onPhone: () -> Unit) {
    val ctx = LocalContext.current
    val machines by Store.machines.collectAsState()
    val phone by Peer.state.collectAsState()
    var cur by remember { mutableStateOf(Api.machine) }
    var bg by remember { mutableStateOf(Prefs.background) }
    val scope = rememberCoroutineScope()
    val pm = ctx.getSystemService(PowerManager::class.java)
    val unrestricted = pm.isIgnoringBatteryOptimizations(ctx.packageName)

    Sheet(onDismiss) {
        SheetTitle(Api.account.ifBlank { "我" })
        if (machines.size > 1) {
            Label("电脑")
            Card {
                val home = Store.home.collectAsState().value
                (listOf(null to "默认") + machines.filter { it.online || it.id == cur }.map { it.id to it.name }).forEachIndexed { i, (id, name) ->
                    if (i > 0) HorizontalDivider(Modifier.padding(horizontal = 16.dp), color = C.line)
                    Row(Modifier.fillMaxWidth().tap {
                        cur = id; Store.useMachine(id)
                    }.padding(horizontal = 16.dp, vertical = 13.dp), verticalAlignment = Alignment.CenterVertically) {
                        I(machineIcon(machines.firstOrNull { it.id == (id ?: home) }), 20.dp, C.ink)
                        Spacer(Modifier.width(12.dp))
                        Text(name, Modifier.weight(1f), fontSize = 15.sp, fontWeight = FontWeight.Bold)
                        if (cur == id) I(Ic.check, 18.dp)
                    }
                }
            }
        }
        Label("通知")
        Card {
            Row(Modifier.fillMaxWidth().tap {
                bg = !bg; Prefs.background = bg
                if (bg) LiveService.start(ctx) else LiveService.stop(ctx)
            }.padding(horizontal = 16.dp, vertical = 13.dp), verticalAlignment = Alignment.CenterVertically) {
                Text("在后台也收通知", Modifier.weight(1f), fontSize = 15.sp, fontWeight = FontWeight.Bold)
                Toggle(bg)
            }
            if (bg && !unrestricted) {
                HorizontalDivider(Modifier.padding(horizontal = 16.dp), color = C.line)
                Row(Modifier.fillMaxWidth().tap {
                    runCatching {
                        ctx.startActivity(Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS, Uri.parse("package:" + ctx.packageName)))
                    }.onFailure {
                        ctx.startActivity(Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.parse("package:" + ctx.packageName)))
                    }
                }.padding(horizontal = 16.dp, vertical = 13.dp), verticalAlignment = Alignment.CenterVertically) {
                    Column(Modifier.weight(1f)) {
                        Text("不让系统关掉后台连接", fontSize = 15.sp, fontWeight = FontWeight.Bold)
                        Text("省电策略选「无限制」", fontSize = 12.5.sp, color = C.mute)
                    }
                    I(Ic.chevron, 18.dp, C.faint)
                }
            }
        }
        UpdateCard()
        Card {
            Row(Modifier.fillMaxWidth().tap(onPhone).padding(horizontal = 16.dp, vertical = 13.dp), verticalAlignment = Alignment.CenterVertically) {
                Text("手机接入", Modifier.weight(1f), fontSize = 15.sp, fontWeight = FontWeight.Bold)
                if (phone == Peer.State.ONLINE) Text("已接入", Modifier.padding(end = 6.dp), fontSize = 13.sp, fontWeight = FontWeight.Bold, color = C.green)
                I(Ic.chevron, 18.dp, C.faint)
            }
        }
        Card {
            Row(Modifier.fillMaxWidth().tap { runCatching { ctx.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(Api.server))) } }
                .padding(horizontal = 16.dp, vertical = 13.dp), verticalAlignment = Alignment.CenterVertically) {
                Text("在浏览器打开完整版", Modifier.weight(1f), fontSize = 15.sp, fontWeight = FontWeight.Bold)
                I(Ic.chevron, 18.dp, C.faint)
            }
            HorizontalDivider(Modifier.padding(horizontal = 16.dp), color = C.line)
            Row(Modifier.fillMaxWidth().tap {
                scope.launch {
                    Peer.unpair()
                    LiveService.stop(ctx)
                    Api.logout()
                    Store.clear()
                    Store.signedOut()
                    onDismiss()
                }
            }.padding(horizontal = 16.dp, vertical = 13.dp)) {
                Text("退出登录", fontSize = 15.sp, fontWeight = FontWeight.Bold, color = C.red)
            }
        }
        Spacer(Modifier.height(4.dp))
    }
}

@Composable
fun Toggle(on: Boolean) {
    Box(Modifier.size(52.dp, 30.dp).clip(RoundedCornerShape(999.dp)).background(if (on) C.ink else Color(0xFFDAD6CE)).padding(4.dp),
        contentAlignment = if (on) Alignment.CenterEnd else Alignment.CenterStart) {
        Box(Modifier.size(22.dp).clip(RoundedCornerShape(11.dp)).background(Color.White))
    }
}
