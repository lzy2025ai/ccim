package im.ccim.app.ui

import android.Manifest
import androidx.activity.compose.BackHandler
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.animation.AnimatedVisibility
import androidx.compose.animation.core.LinearEasing
import androidx.compose.animation.core.animateFloatAsState
import androidx.compose.animation.core.tween
import androidx.compose.animation.fadeIn
import androidx.compose.animation.fadeOut
import androidx.compose.animation.slideInVertically
import androidx.compose.animation.slideOutVertically
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.gestures.awaitEachGesture
import androidx.compose.foundation.gestures.awaitFirstDown
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.RowScope
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.navigationBarsPadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableLongStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.draw.shadow
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.hapticfeedback.HapticFeedbackType
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.platform.LocalHapticFeedback
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import im.ccim.app.Desk
import im.ccim.app.DeskTurn
import im.ccim.app.Entry
import im.ccim.app.Mic
import im.ccim.app.Store
import im.ccim.app.Talk
import im.ccim.app.TalkState
import im.ccim.app.TalkStep
import im.ccim.app.TalkTo
import im.ccim.app.a
import im.ccim.app.s
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.serialization.json.JsonObject
import kotlin.math.PI
import kotlin.math.abs
import kotlin.math.max
import kotlin.math.sin

/** 「按住说话」那一条：按住说、松开发；上滑取消；右滑或点一下就锁定，不用一直按着。 */
@Composable
fun TalkPill(to: TalkTo, modifier: Modifier = Modifier, height: Dp = 60.dp, size: Float = 16.5f) {
    val target by rememberUpdatedState(to)
    val buzz = LocalHapticFeedback.current
    val askMic = rememberLauncherForActivityResult(ActivityResultContracts.RequestPermission()) {
        if (!it) Store.toast.tryEmit("要用麦克风才能说话，可以在系统设置里打开")
    }
    Row(
        modifier.height(height).clip(RoundedCornerShape(height / 2)).background(C.ink).pointerInput(Unit) {
            awaitEachGesture {
                val down = awaitFirstDown()
                if (!Mic.granted()) { askMic.launch(Manifest.permission.RECORD_AUDIO); return@awaitEachGesture }
                if (!Talk.begin(target)) return@awaitEachGesture
                buzz.performHapticFeedback(HapticFeedbackType.LongPress)
                var cancelling = false
                while (true) {
                    val ev = awaitPointerEvent()
                    val ch = ev.changes.firstOrNull { it.id == down.id } ?: break
                    ch.consume()
                    val up = down.position.y - ch.position.y
                    val right = ch.position.x - down.position.x
                    if (up < 60.dp.toPx() && right > 72.dp.toPx()) {
                        buzz.performHapticFeedback(HapticFeedbackType.LongPress)
                        Talk.lock()
                        return@awaitEachGesture
                    }
                    if ((up > 90.dp.toPx()) != cancelling) {
                        cancelling = !cancelling
                        buzz.performHapticFeedback(HapticFeedbackType.TextHandleMove)
                        Talk.aim(cancelling)
                    }
                    if (!ch.pressed) {
                        when {
                            cancelling -> Talk.cancel()
                            ch.uptimeMillis - down.uptimeMillis < 350 -> Talk.lock()      // 点了一下：锁定，说完再点发送
                            else -> Talk.finish()
                        }
                        break
                    }
                }
            }
        },
        verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(9.dp, Alignment.CenterHorizontally),
    ) {
        I(Ic.mic, (size * 1.35f).dp, Color.White)
        Text("按住说话", color = Color.White, fontSize = size.sp, fontWeight = FontWeight.ExtraBold)
    }
}

/** 正在说、正在识别：盖在整个页面上。按着的手势还在下面那一条上，这里只管画和锁定后的按钮。 */
@Composable
fun TalkOverlay() {
    val st by Talk.state.collectAsState()
    val on = st?.step == TalkStep.Rec || st?.step == TalkStep.Finish
    var shown by remember { mutableStateOf<TalkState?>(null) }
    if (on) shown = st
    if (on) BackHandler { Talk.cancel() }
    Box(Modifier.fillMaxSize()) {
        AnimatedVisibility(on, enter = fadeIn(tween(120)), exit = fadeOut(tween(160))) {
            // 锁定以后才挡住下面的点击；按着的时候手势归下面那一条
            Box(Modifier.fillMaxSize().background(C.paper.copy(alpha = 0.78f)).then(if (st?.locked == true || st?.step == TalkStep.Finish) Modifier.plainTap {} else Modifier))
        }
        AnimatedVisibility(on, Modifier.align(Alignment.BottomCenter), enter = slideInVertically(tween(180)) { it / 3 } + fadeIn(tween(120)),
            exit = slideOutVertically(tween(180)) { it / 3 } + fadeOut(tween(140))) {
            shown?.let { Panel(it) }
        }
    }
}

@Composable
private fun Panel(s: TalkState) {
    val take = Talk.take
    val text = take?.text?.collectAsState()?.value ?: ""
    val note = take?.note?.collectAsState()?.value
    val levels = take?.levels?.collectAsState()?.value ?: emptyList()
    val finishing = s.step == TalkStep.Finish
    val dim = Color(0xFFA8A399)
    Column(
        Modifier.fillMaxWidth().clip(RoundedCornerShape(topStart = 34.dp, topEnd = 34.dp)).background(C.ink)
            .navigationBarsPadding().padding(top = 24.dp, bottom = 22.dp),
    ) {
        Row(Modifier.padding(horizontal = 24.dp), verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(10.dp)) {
            Avatar(s.to.avatar, 32.dp, 10.dp)
            Text("说给${s.to.name}", Modifier.weight(1f), color = Color.White, fontSize = 15.5.sp, fontWeight = FontWeight.Bold, maxLines = 1, overflow = TextOverflow.Ellipsis)
            Clock(take?.startedAt ?: 0, !finishing)
        }
        // 说得长时只看最新说的几行，能往回翻
        val scroll = rememberScrollState()
        LaunchedEffect(text) { scroll.scrollTo(scroll.maxValue) }
        Box(Modifier.fillMaxWidth().heightIn(min = 130.dp, max = 250.dp).padding(horizontal = 24.dp, vertical = 18.dp).verticalScroll(scroll)) {
            Text(
                text.ifBlank { note ?: if (finishing) "正在转成文字" else "在听，说吧" },
                color = if (s.cancelling || text.isBlank()) dim else Color.White,
                fontSize = 24.sp, lineHeight = 36.sp, fontWeight = FontWeight.Bold,
            )
        }
        DotWave(levels, Modifier.fillMaxWidth().height(124.dp), if (s.cancelling) Color(0xFF6B665E) else Color.White, still = finishing)
        Spacer(Modifier.height(14.dp))
        Row(Modifier.fillMaxWidth().padding(horizontal = 24.dp).height(84.dp), verticalAlignment = Alignment.CenterVertically) {
            if (finishing) Box(Modifier.fillMaxWidth(), contentAlignment = Alignment.Center) {
                CircularProgressIndicator(Modifier.size(28.dp), color = Color.White, strokeWidth = 2.6.dp, trackColor = Color(0xFF3A3833))
            } else if (s.locked) {
                PanelButton("取消", false) { Talk.cancel() }
                Spacer(Modifier.width(12.dp))
                PanelButton("发送", true) { Talk.finish() }
            } else {
                Text(if (s.cancelling) "松开取消" else "上滑取消", Modifier.weight(1f), color = if (s.cancelling) Color(0xFFFF8F7C) else dim, fontSize = 14.sp, fontWeight = FontWeight.Bold)
                Box(Modifier.size(92.dp).clip(CircleShape).background(Color.White.copy(alpha = 0.14f)), contentAlignment = Alignment.Center) {
                    Box(Modifier.size(74.dp).clip(CircleShape).background(if (s.cancelling) C.red else Color.White), contentAlignment = Alignment.Center) {
                        I(if (s.cancelling) Ic.close else Ic.mic, 30.dp, if (s.cancelling) Color.White else C.ink)
                    }
                }
                Text("右滑锁定", Modifier.weight(1f), color = dim, fontSize = 14.sp, fontWeight = FontWeight.Bold, textAlign = TextAlign.End)
            }
        }
    }
}

@Composable
private fun RowScope.PanelButton(text: String, primary: Boolean, onClick: () -> Unit) {
    Box(
        Modifier.weight(1f).height(58.dp).clip(RoundedCornerShape(29.dp)).background(if (primary) Color.White else Color(0xFF34322E)).tap(onClick),
        contentAlignment = Alignment.Center,
    ) { Text(text, color = if (primary) C.ink else Color.White, fontSize = 16.5.sp, fontWeight = FontWeight.ExtraBold) }
}

@Composable
private fun Clock(from: Long, running: Boolean) {
    var now by remember { mutableLongStateOf(System.currentTimeMillis()) }
    LaunchedEffect(from, running) { while (running) { now = System.currentTimeMillis(); delay(250) } }
    Text(mmss(now - from), color = Color(0xFFA8A399), fontSize = 15.sp, fontWeight = FontWeight.SemiBold)
}

fun mmss(ms: Long): String = (max(0, ms) / 1000).let { "%d:%02d".format(it / 60, it % 60) }

/** 点阵声波：和页面底上的点是同一套，声音大的地方点变大。最新的声音在中间，往两边散开。 */
@Composable
fun DotWave(levels: List<Float>, modifier: Modifier, color: Color, step: Dp = 13.dp, still: Boolean = false) {
    val grow by animateFloatAsState(if (still) 0f else 1f, tween(400), label = "wave")
    val last by animateFloatAsState(levels.lastOrNull() ?: 0f, tween(100, easing = LinearEasing), label = "level")
    Canvas(modifier) {
        val g = step.toPx()
        val cols = (size.width / g).toInt()
        val rows = (size.height / g).toInt() or 1
        val x0 = (size.width - (cols - 1) * g) / 2
        val y0 = (size.height - (rows - 1) * g) / 2
        val mid = (rows - 1) / 2f
        for (c in 0 until cols) {
            val from = abs(c - (cols - 1) / 2f)
            val lv = if (from < 1f) last else levels.getOrElse(levels.size - 1 - from.toInt()) { 0f }
            val edge = sin(PI * (c + 0.5) / cols).toFloat()
            val e = max(0.06f, lv * (0.35f + 0.65f * edge)) * grow
            for (r in 0 until rows) {
                val k = (1f - abs(r - mid) / mid / e).coerceIn(0f, 1f)
                drawCircle(color, g * (0.07f + 0.36f * (k * 1.5f).coerceAtMost(1f) * (0.18f + e * 3f).coerceAtMost(1f)), Offset(x0 + c * g, y0 + r * g), alpha = if (k > 0) 1f else 0.28f)
            }
        }
    }
}

/** 刚说完的那一句：等撤回、没发出去、总台的安排，都在输入区上面这张卡里。showDesk：首页才显示总台的安排。 */
@Composable
fun TalkCard(modifier: Modifier = Modifier, showDesk: Boolean, chat: String? = null) {
    val st by Talk.state.collectAsState()
    val turn by Desk.turn.collectAsState()
    val s = st?.takeIf { (it.step == TalkStep.Hold || it.step == TalkStep.Failed) && (showDesk || it.to.chat == chat || it.to.desk && Desk.isDesk(chat)) }
    val t = turn?.takeIf { showDesk && s == null }
    AnimatedVisibility(s != null || t != null, modifier, enter = slideInVertically(tween(200)) { it / 4 } + fadeIn(tween(160)), exit = fadeOut(tween(140))) {
        Column(
            Modifier.fillMaxWidth().shadow(18.dp, RoundedCornerShape(22.dp), ambientColor = Color(0x55503C1E), spotColor = Color(0x55503C1E))
                .clip(RoundedCornerShape(22.dp)).background(Color.White),
        ) {
            if (s != null) Said(s) else if (t != null) Arranged(t)
        }
    }
}

@Composable
private fun Said(s: TalkState) {
    val failed = s.step == TalkStep.Failed
    CardHead(s.to.avatar, if (failed) s.error ?: "没发出去" else "发给${s.to.name}") {
        if (!failed) TextButton1("撤回") { Talk.withdraw() }
        else CloseButton { if (s.text.isBlank()) Talk.cancel() else Talk.withdraw() }
    }
    if (s.text.isNotBlank()) Words(s.text, 4)
    if (failed) Row(Modifier.padding(start = 56.dp, end = 16.dp, top = 6.dp, bottom = 16.dp), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
        if (s.text.isNotBlank()) PillButton("放进输入框", dark = false, modifier = Modifier.weight(1f)) { Talk.withdraw() }
        PillButton("重试", dark = true, modifier = Modifier.weight(1f)) { Talk.retry() }
    } else {
        // 还剩多久能撤回：一条慢慢变短的线
        var on by remember(s.until) { mutableStateOf(true) }
        LaunchedEffect(s.until) { on = false }
        val left by animateFloatAsState(if (on) 1f else 0f, tween(Talk.HOLD.toInt(), easing = LinearEasing), label = "left")
        Box(Modifier.padding(top = 8.dp).fillMaxWidth().height(3.dp).background(C.line)) { Box(Modifier.fillMaxWidth(left).height(3.dp).background(C.ink)) }
    }
}

@Composable
private fun Arranged(t: DeskTurn) {
    val scope = androidx.compose.runtime.rememberCoroutineScope()
    val n = t.works.size
    val open = { Store.openChat(t.chat, t.machine) }
    CardHead(Desk.AVATAR, when {
        t.choices != null && n == 0 -> t.choices.o.s("q") ?: "你说的是哪一件？"
        n > 0 && t.works.all { it.o.s("state") == "done" } -> if (n == 1) "做完了" else "${n} 件都做完了"
        n == 1 -> "安排好了"
        n > 1 -> "安排好了 $n 件"
        t.busy -> "正在安排"
        else -> Desk.TITLE
    }, onClick = open) { CloseButton { Desk.close() } }
    // 有了安排就看安排；总台回来汇报、或者直接回答的，看它说的话
    val report = t.answer.isNotBlank() && (n == 0 && t.choices == null || t.works.any { it.o.s("state") != "working" })
    if (report) Text(im.ccim.app.plain(t.answer), Modifier.fillMaxWidth().tap(open).padding(start = 56.dp, end = 18.dp, top = 4.dp, bottom = 10.dp),
        fontSize = 14.5.sp, lineHeight = 22.sp, color = C.ink, maxLines = 6, overflow = TextOverflow.Ellipsis)
    else Words(t.text, 2)
    Column(Modifier.heightIn(max = 300.dp).verticalScroll(rememberScrollState())) {
        t.works.forEach { WorkRow(it, t.steps[it.o.s("chat")], t.machine) }
        if (n == 0) t.choices?.let { c ->
            ChoiceRows(c) { item -> scope.launch { runCatching { Desk.pick(t.chat, t.machine, item) }.onFailure { Store.toast.tryEmit(it.message ?: "没发出去") } } }
        }
    }
    Spacer(Modifier.height(6.dp))
}

@Composable
private fun CardHead(avatar: String?, title: String, onClick: (() -> Unit)? = null, right: @Composable () -> Unit) {
    Row(Modifier.fillMaxWidth().then(if (onClick != null) Modifier.tap(onClick) else Modifier).padding(start = 16.dp, end = 8.dp, top = 8.dp),
        verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(10.dp)) {
        Avatar(avatar, 30.dp, 10.dp)
        Text(title, Modifier.weight(1f), fontSize = 15.5.sp, fontWeight = FontWeight.ExtraBold, color = C.ink, maxLines = 2, overflow = TextOverflow.Ellipsis)
        right()
    }
}

@Composable
private fun Words(text: String, lines: Int) = Text(text, Modifier.padding(start = 56.dp, end = 18.dp, top = 2.dp, bottom = 8.dp),
    fontSize = 14.sp, lineHeight = 21.sp, color = C.mute, maxLines = lines, overflow = TextOverflow.Ellipsis)

@Composable
private fun TextButton1(text: String, onClick: () -> Unit) =
    Box(Modifier.height(44.dp).clip(RoundedCornerShape(22.dp)).tap(onClick).padding(horizontal = 12.dp), contentAlignment = Alignment.Center) {
        Text(text, fontSize = 14.5.sp, fontWeight = FontWeight.Bold, color = C.ink)
    }

@Composable
private fun CloseButton(onClick: () -> Unit) =
    Box(Modifier.size(44.dp).clip(CircleShape).tap(onClick), contentAlignment = Alignment.Center) { I(Ic.close, 18.dp, C.mute) }

/** 派出去的一件事：谁在做、做到哪，点进去是那个对话。首页的卡片和总台对话里都用。 */
@Composable
fun WorkRow(e: Entry, step: String?, machine: String?) {
    val state = e.o.s("state")
    val agent = Store.agentOf(e.o.s("agent"))
    Row(Modifier.fillMaxWidth().tap { e.o.s("chat")?.let { Store.openChat(it, machine) } }.padding(horizontal = 16.dp, vertical = 10.dp),
        verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(12.dp)) {
        Avatar(agent?.avatar)
        Column(Modifier.weight(1f)) {
            Text(e.o.s("title") ?: "", fontSize = 15.5.sp, fontWeight = FontWeight.Bold, color = C.ink, maxLines = 1, overflow = TextOverflow.Ellipsis)
            Spacer(Modifier.height(3.dp))
            Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                if (state == "working") Breathing()
                Text(when (state) {
                    "working" -> step ?: listOfNotNull(agent?.name, if (e.o.s("desk") == "continue") "接着原来的对话做" else "新开对话在做").joinToString("，")
                    "done" -> "做完了"
                    "error" -> "出错停下了"
                    "stopped" -> "停下了"
                    "moved" -> "已改派"
                    else -> "没做完"
                }, fontSize = 13.5.sp, color = if (state == "error") C.red else C.mute, maxLines = 1, overflow = TextOverflow.Ellipsis)
            }
        }
        I(Ic.chevron, 16.dp, C.faint)
    }
}

/** 总台反问「你说的是哪一件」时的候选。 */
@Composable
fun ChoiceRows(c: Entry, onPick: (JsonObject?) -> Unit) {
    c.o.a("items").mapNotNull { it as? JsonObject }.forEach { item ->
        val agent = Store.agentOf(item.s("agent"))
        Row(Modifier.fillMaxWidth().tap { onPick(item) }.padding(horizontal = 16.dp, vertical = 10.dp),
            verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(12.dp)) {
            Avatar(agent?.avatar)
            Column(Modifier.weight(1f)) {
                Text(item.s("title") ?: "", fontSize = 15.5.sp, fontWeight = FontWeight.Bold, maxLines = 1, overflow = TextOverflow.Ellipsis)
                Text(listOfNotNull(agent?.name, item.s("at")?.let(::whenText)?.takeIf { it.isNotBlank() }).joinToString("，"), fontSize = 13.5.sp, color = C.mute, maxLines = 1)
            }
        }
    }
    Text("都不是，新开一个", Modifier.fillMaxWidth().tap { onPick(null) }.padding(start = 66.dp, top = 12.dp, bottom = 12.dp), fontSize = 14.5.sp, fontWeight = FontWeight.Bold, color = C.mute)
}
