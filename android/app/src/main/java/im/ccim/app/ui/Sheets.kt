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
import im.ccim.app.baseName
import kotlinx.coroutines.launch

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun Sheet(onDismiss: () -> Unit, content: @Composable ColumnScope.() -> Unit) {
    ModalBottomSheet(
        onDismiss, sheetState = rememberModalBottomSheetState(skipPartiallyExpanded = true),
        containerColor = C.paper, shape = RoundedCornerShape(topStart = 28.dp, topEnd = 28.dp),
        dragHandle = { Box(Modifier.padding(top = 10.dp, bottom = 6.dp).size(40.dp, 4.5.dp).clip(RoundedCornerShape(9.dp)).background(Color(0xFFC9C4BA))) },
    ) {
        Column(Modifier.fillMaxWidth().dotted().verticalScroll(rememberScrollState()).padding(start = 16.dp, end = 16.dp, bottom = 24.dp).navigationBarsPadding(),
            verticalArrangement = Arrangement.spacedBy(13.dp), content = content)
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

@Composable
fun NewChatSheet(onDismiss: () -> Unit, onCreated: (String) -> Unit) {
    val bases by Store.readyBases.collectAsState()
    var temp by remember { mutableStateOf(false) }
    var base by remember { mutableStateOf(bases.firstOrNull() ?: "claude") }
    var busy by remember { mutableStateOf(false) }
    val scope = rememberCoroutineScope()

    fun create(agent: String?) {
        if (busy) return
        busy = true
        scope.launch {
            runCatching { Store.newChat(agent, if (agent == null) base else null) }
                .onSuccess { onCreated(it) }
                .onFailure { Store.toast.tryEmit(it.message ?: "没建成") }
            busy = false
        }
    }

    Sheet(onDismiss) {
        SheetTitle(if (busy) "正在开对话" else "和谁说")
        AgentGrid(recentAgents(), null, temp) { a -> if (a == null) temp = true else create(a.id) }
        if (temp) {
            Label("用哪个")
            BasePicker(bases, base) { base = it }
            PillButton("开始", dark = true, modifier = Modifier.fillMaxWidth().height(52.dp), enabled = !busy) { create(null) }
        }
    }
}

@Composable
fun AccountSheet(onDismiss: () -> Unit) {
    val ctx = LocalContext.current
    val machines by Store.machines.collectAsState()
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
                (listOf(null to "默认") + machines.filter { it.online || it.id == cur }.map { it.id to it.name }).forEachIndexed { i, (id, name) ->
                    if (i > 0) HorizontalDivider(Modifier.padding(horizontal = 16.dp), color = C.line)
                    Row(Modifier.fillMaxWidth().tap {
                        cur = id; Api.machine = id; Store.clear(); Store.refresh(full = true)
                    }.padding(horizontal = 16.dp, vertical = 13.dp), verticalAlignment = Alignment.CenterVertically) {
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
        Card {
            Row(Modifier.fillMaxWidth().tap { runCatching { ctx.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(Api.server))) } }
                .padding(horizontal = 16.dp, vertical = 13.dp), verticalAlignment = Alignment.CenterVertically) {
                Text("在浏览器打开完整版", Modifier.weight(1f), fontSize = 15.sp, fontWeight = FontWeight.Bold)
                I(Ic.chevron, 18.dp, C.faint)
            }
            HorizontalDivider(Modifier.padding(horizontal = 16.dp), color = C.line)
            Row(Modifier.fillMaxWidth().tap {
                scope.launch {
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
