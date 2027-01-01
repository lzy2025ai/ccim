package im.ccim.app.ui

import androidx.compose.animation.core.animateDpAsState
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.navigationBarsPadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.statusBarsPadding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.BasicTextField
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Text
import androidx.compose.material3.pulltorefresh.PullToRefreshBox
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.derivedStateOf
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.draw.shadow
import androidx.compose.ui.focus.FocusRequester
import androidx.compose.ui.focus.focusRequester
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.SolidColor
import androidx.compose.ui.layout.onSizeChanged
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import im.ccim.app.Api
import im.ccim.app.ChatRow
import im.ccim.app.Desk
import im.ccim.app.Entry
import im.ccim.app.Store
import im.ccim.app.Talk
import im.ccim.app.TalkStep
import im.ccim.app.TalkTo
import im.ccim.app.s
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import java.time.LocalDate

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun ListScreen(onOpen: (ChatRow) -> Unit, onNew: () -> Unit, onAccount: () -> Unit) {
    val chats by Store.chats.collectAsState()
    val tasks by Store.tasks.collectAsState()
    val asks by Store.asks.collectAsState()
    val refreshing by Store.refreshing.collectAsState()
    val offline by Store.offline.collectAsState()
    val next by Store.next.collectAsState()
    var searching by remember { mutableStateOf(false) }
    var query by remember { mutableStateOf("") }
    var found by remember { mutableStateOf<List<ChatRow>?>(null) }
    val list = rememberLazyListState()

    LaunchedEffect(query) {
        if (query.isBlank()) { found = null; return@LaunchedEffect }
        delay(350)
        found = runCatching { Store.search(query.trim()) }.getOrNull() ?: emptyList()
    }
    val nearEnd by remember { derivedStateOf { list.layoutInfo.visibleItemsInfo.lastOrNull()?.index?.let { it >= list.layoutInfo.totalItemsCount - 3 } == true } }
    LaunchedEffect(nearEnd, next) { if (nearEnd && next != null && found == null) Store.loadMore() }

    // 在干活、等你处理的单独成组，下面的分组里不再重复
    val busyRows = tasks.busy.filter { b -> tasks.waiting.none { it.id == b.id } }
    val topIds = (tasks.waiting + busyRows).map { it.id }.toSet()
    val pinned = chats.filter { it.pinned && it.id !in topIds }
    val rest = chats.filter { !it.pinned && it.id !in topIds }
    val guest by Store.guest.collectAsState()
    val deskId by Desk.id.collectAsState()
    val deskLast by Desk.last.collectAsState()
    val turn by Desk.turn.collectAsState()
    val talking by Talk.state.collectAsState()
    val desk = remember(deskId, deskLast, turn?.busy) { Desk.row() }.takeIf { !guest }
    val carded = turn != null || talking?.step == TalkStep.Hold || talking?.step == TalkStep.Failed
    val scope = rememberCoroutineScope()
    // 点上面的数字跳到对应那组（第 0 项是顶部）
    fun jump(key: String) {
        val i = list.layoutInfo.visibleItemsInfo.firstOrNull { it.key == key }?.index
            ?: listOfNotNull("head", if (busyRows.isNotEmpty()) "busy" else null, if (tasks.waiting.isNotEmpty()) "wait" else null).indexOf(key)
        if (i >= 0) scope.launch { list.animateScrollToItem(i) }
    }
    val today = LocalDate.now()
    val groups = listOf(
        "今天" to rest.filter { dayOf(it.lastActive) == today },
        "昨天" to rest.filter { dayOf(it.lastActive) == today.minusDays(1) },
        "更早" to rest.filter { dayOf(it.lastActive).let { d -> d == null || d < today.minusDays(1) } },
    ).filter { it.second.isNotEmpty() }

    Box(Modifier.fillMaxSize().dotted()) {
        PullToRefreshBox(refreshing, onRefresh = { Store.refresh(full = true) }, Modifier.fillMaxSize()) {
            LazyColumn(
                Modifier.fillMaxSize(), state = list,
                contentPadding = PaddingValues(start = 16.dp, end = 16.dp, bottom = if (carded) 330.dp else 120.dp),
                verticalArrangement = Arrangement.spacedBy(14.dp),
            ) {
                item("head") {
                    Column(Modifier.statusBarsPadding().padding(top = 10.dp), verticalArrangement = Arrangement.spacedBy(14.dp)) {
                        Row(verticalAlignment = Alignment.CenterVertically) {
                            Text("对话", Modifier.weight(1f), fontSize = 28.sp, fontWeight = FontWeight.Black, color = C.ink)
                            RoundButton(onClick = { searching = !searching; if (!searching) query = "" }) { I(if (searching) Ic.close else Ic.search) }
                            Spacer(Modifier.width(10.dp))
                            Box(Modifier.size(42.dp).clip(CircleShape).background(C.ink).tap(onAccount), contentAlignment = Alignment.Center) {
                                Text(Api.account.trim().take(1).ifBlank { "我" }, color = Color.White, fontWeight = FontWeight.ExtraBold, fontSize = 16.sp)
                            }
                        }
                        if (searching) SearchField(query) { query = it }
                        else Row(Modifier.padding(horizontal = 4.dp), horizontalArrangement = Arrangement.spacedBy(28.dp), verticalAlignment = Alignment.Bottom) {
                            Stat(tasks.busy.size, "个对话", "在干活") { jump("busy") }
                            Stat(tasks.fresh, "条", "新回答") { jump("wait") }
                        }
                        offline?.let {
                            Text(it, Modifier.fillMaxWidth().clip(RoundedCornerShape(14.dp)).background(Color.White).padding(12.dp),
                                color = C.red, fontSize = 13.5.sp)
                        }
                        UpdateBanner()
                    }
                }
                val shown = found
                if (shown != null) {
                    item("found") {
                        Card {
                            GroupTitle(if (shown.isEmpty()) "没找到" else "搜索结果")
                            shown.forEachIndexed { i, r -> ChatRowItem(r, i == 0) { onOpen(r) } }
                            Spacer(Modifier.height(4.dp))
                        }
                    }
                } else {
                    if (busyRows.isNotEmpty()) item("busy") {
                        Card {
                            GroupTitle("在干活")
                            busyRows.forEachIndexed { i, r -> ChatRowItem(r, i == 0, busyChip = false) { onOpen(r) } }
                            Spacer(Modifier.height(4.dp))
                        }
                    }
                    if (tasks.waiting.isNotEmpty()) item("wait") {
                        WaitingCard(tasks.waiting, asks, onOpen)
                    }
                    if (pinned.isNotEmpty() || desk != null) item("pin") {
                        Card {
                            GroupTitle("置顶")
                            (listOfNotNull(desk) + pinned).forEachIndexed { i, r -> ChatRowItem(r, i == 0) { onOpen(r) } }
                            Spacer(Modifier.height(4.dp))
                        }
                    }
                    for ((title, rows) in groups) item("g-$title") {
                        Card {
                            GroupTitle(title)
                            rows.forEachIndexed { i, r -> ChatRowItem(r, i == 0) { onOpen(r) } }
                            Spacer(Modifier.height(4.dp))
                        }
                    }
                    if (chats.isEmpty() && !refreshing) item("empty") {
                        Card {
                            Text(if (guest) "还没有对话，点右下角开一个" else "还没有对话，按住下面说一件事", Modifier.padding(20.dp), color = C.mute, fontSize = 14.5.sp)
                        }
                    }
                }
            }
        }
        // 底部渐隐，按钮浮在上面
        var card by remember { mutableIntStateOf(0) }
        val fade by animateDpAsState(110.dp + if (card > 0) with(LocalDensity.current) { card.toDp() } + 60.dp else 0.dp, label = "fade")
        Box(Modifier.align(Alignment.BottomCenter).fillMaxWidth().height(fade).background(
            androidx.compose.ui.graphics.Brush.verticalGradient(0f to Color.Transparent, (if (card > 0) 0.22f else 1f) to C.paper.copy(alpha = 0.95f))))
        if (!guest) Column(Modifier.align(Alignment.BottomCenter).navigationBarsPadding().padding(start = 16.dp, end = 16.dp, bottom = 18.dp),
            verticalArrangement = Arrangement.spacedBy(14.dp)) {
            TalkCard(Modifier.onSizeChanged { card = it.height }, showDesk = true)
            Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(10.dp)) {
                DockButton(onNew) { I(Ic.plus, 24.dp) }
                TalkPill(TalkTo(true, null, Desk.TITLE, Desk.AVATAR, Api.machine), Modifier.weight(1f).shadow(14.dp, RoundedCornerShape(30.dp), ambientColor = C.ink, spotColor = C.ink))
            }
        } else Row(
            Modifier.align(Alignment.BottomEnd).navigationBarsPadding().padding(end = 18.dp, bottom = 18.dp)
                .shadow(14.dp, RoundedCornerShape(20.dp), ambientColor = C.ink, spotColor = C.ink)
                .clip(RoundedCornerShape(20.dp)).background(C.ink).tap(onNew).padding(horizontal = 22.dp, vertical = 16.dp),
            verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp),
        ) {
            I(Ic.plus, 20.dp, Color.White)
            Text("新对话", color = Color.White, fontWeight = FontWeight.ExtraBold, fontSize = 15.5.sp)
        }
    }
}

@Composable
fun DockButton(onClick: () -> Unit, content: @Composable () -> Unit) {
    Box(
        Modifier.size(60.dp).shadow(10.dp, CircleShape, ambientColor = Color(0x66503C1E), spotColor = Color(0x66503C1E)).clip(CircleShape).background(Color.White).tap(onClick),
        contentAlignment = Alignment.Center,
    ) { content() }
}

@Composable
fun RoundButton(onClick: () -> Unit, content: @Composable () -> Unit) {
    Box(
        Modifier.size(42.dp).clip(CircleShape).background(Color.White).border(1.5.dp, C.border, CircleShape).tap(onClick),
        contentAlignment = Alignment.Center,
    ) { content() }
}

@Composable
private fun Stat(n: Int, a: String, b: String, onClick: () -> Unit) {
    Row(if (n > 0) Modifier.plainTap(onClick) else Modifier, verticalAlignment = Alignment.Bottom, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
        Text("$n", style = BigNumber, color = if (n == 0) C.faint else C.ink)
        Column(Modifier.padding(bottom = 6.dp)) {
            Text(a, fontSize = 15.sp, fontWeight = FontWeight.Bold, color = if (n == 0) C.faint else C.ink, lineHeight = 19.sp)
            Text(b, fontSize = 15.sp, fontWeight = FontWeight.Bold, color = if (n == 0) C.faint else C.ink, lineHeight = 19.sp)
        }
    }
}

@Composable
private fun SearchField(q: String, onChange: (String) -> Unit) {
    val focus = remember { FocusRequester() }
    LaunchedEffect(Unit) { focus.requestFocus() }
    val shape = RoundedCornerShape(999.dp)
    Row(
        Modifier.fillMaxWidth().clip(shape).background(Color.White).border(1.5.dp, C.border, shape).padding(horizontal = 16.dp, vertical = 12.dp),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        I(Ic.search, 18.dp, C.faint)
        Spacer(Modifier.width(8.dp))
        BasicTextField(q, onChange, Modifier.weight(1f).focusRequester(focus), singleLine = true,
            textStyle = TextStyle(fontSize = 15.5.sp, color = C.ink), cursorBrush = SolidColor(C.ink),
            decorationBox = { inner -> Box { if (q.isEmpty()) Text("搜索对话", color = C.faint, fontSize = 15.5.sp); inner() } })
    }
}

@Composable
private fun WaitingCard(rows: List<ChatRow>, asks: Map<String, Entry>, onOpen: (ChatRow) -> Unit) {
    var all by remember { mutableStateOf(false) }
    val scope = rememberCoroutineScope()
    var doing by remember { mutableStateOf<String?>(null) }
    val shown = if (all) rows else rows.take(3)
    Card {
        GroupTitle("等你处理")
        shown.forEachIndexed { i, r ->
            val card = asks[r.id]
            ChatRowItem(r.copy(brief = card?.let { it.o.s("title") } ?: r.brief), i == 0) { onOpen(r) }
            if (card != null) {
                val (label, cmd) = splitCommand(card.o.s("body") ?: "")
                Column(Modifier.padding(start = 66.dp, end = 16.dp, bottom = 12.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
                    if (cmd != null) CodeLine(cmd) else if (label.isNotBlank()) Text(label, fontSize = 13.5.sp, color = C.ink, maxLines = 4, overflow = TextOverflow.Ellipsis)
                    if (doing == r.id) Text("正在处理", color = C.mute, fontSize = 13.sp)
                    else CardButtons(card) { value ->
                        doing = r.id
                        scope.launch {
                            runCatching { Store.action(r.id, card, value, r.machine) }
                                .onSuccess { t -> t?.let { Store.toast.tryEmit(it) } }
                                .onFailure { Store.toast.tryEmit(it.message ?: "没处理成功") }
                            doing = null
                        }
                    }
                }
            }
        }
        if (rows.size > 3) {
            Text(if (all) "收起" else "还有 ${rows.size - 3} 件", Modifier.fillMaxWidth().tap { all = !all }.padding(vertical = 12.dp),
                color = C.mute, fontSize = 13.5.sp, fontWeight = FontWeight.Bold, textAlign = androidx.compose.ui.text.style.TextAlign.Center)
        } else Spacer(Modifier.height(4.dp))
    }
}
