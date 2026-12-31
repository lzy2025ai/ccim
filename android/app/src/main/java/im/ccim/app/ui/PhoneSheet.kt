package im.ccim.app.ui

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
import androidx.lifecycle.compose.LocalLifecycleOwner
import im.ccim.app.Store
import im.ccim.app.phone.Peer
import im.ccim.app.phone.Perms
import im.ccim.app.phone.PhoneLog
import kotlinx.coroutines.launch
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/** 手机接入（#1086）：让电脑上的 Agent 使用这台手机，权限清单，最近的操作。 */
@Composable
fun PhoneSheet(onDismiss: () -> Unit) {
    val ctx = LocalContext.current
    val state by Peer.state.collectAsState()
    val hub by Peer.hubName.collectAsState()
    val log by PhoneLog.items.collectAsState()
    var busy by remember { mutableStateOf(false) }
    var tick by remember { mutableIntStateOf(0) }     // 从系统设置回来时重新看一遍权限
    val scope = rememberCoroutineScope()
    val owner = LocalLifecycleOwner.current
    DisposableEffect(owner) {
        val obs = LifecycleEventObserver { _, e -> if (e == Lifecycle.Event.ON_RESUME) tick++ }
        owner.lifecycle.addObserver(obs)
        onDispose { owner.lifecycle.removeObserver(obs) }
    }
    val on = state != Peer.State.OFF

    fun toggle() {
        if (busy) return
        busy = true
        scope.launch {
            runCatching { if (on) Peer.unpair() else Peer.pair() }
                .onFailure { Store.toast.tryEmit(it.message ?: "没接上") }
            busy = false
        }
    }

    Sheet(onDismiss) {
        SheetTitle("手机接入")
        Card {
            Row(Modifier.fillMaxWidth().tap(::toggle).padding(horizontal = 16.dp, vertical = 13.dp), verticalAlignment = Alignment.CenterVertically) {
                Column(Modifier.weight(1f)) {
                    Text("让电脑上的 Agent 使用这台手机", fontSize = 15.sp, fontWeight = FontWeight.Bold, color = C.ink)
                    val sub = when {
                        busy -> if (on) "正在断开" else "正在接入"
                        state == Peer.State.ONLINE -> "已接入" + (hub.takeIf { it.isNotBlank() }?.let { "「$it」" } ?: "")
                        state == Peer.State.CONNECTING -> "连接中"
                        else -> null
                    }
                    if (sub != null) Text(sub, fontSize = 12.5.sp, color = if (state == Peer.State.ONLINE && !busy) C.green else C.mute)
                }
                Toggle(on)
            }
        }

        Label("权限")
        key(tick) {
            val rows = listOf(
                Triple("accessibility", "无障碍", "看屏幕、点和输入") to Perms.accessibility(),
                Triple("files", "所有文件访问", "清理空间、传文件") to Perms.files(),
                Triple("notifications", "通知读取", "查看收到的通知") to Perms.notifications(ctx),
                Triple("install", "安装应用", "替你装 App") to Perms.install(ctx),
                Triple("usage", "使用情况访问", "看各 App 占多少空间") to Perms.usage(ctx),
                Triple("background", "后台常驻", "省电策略选「无限制」") to Perms.background(ctx),
            )
            Card {
                rows.forEachIndexed { i, (r, ok) ->
                    if (i > 0) HorizontalDivider(Modifier.padding(horizontal = 16.dp), color = C.line)
                    Row(Modifier.fillMaxWidth().tap { Perms.open(ctx, r.first) }.padding(horizontal = 16.dp, vertical = 12.dp),
                        verticalAlignment = Alignment.CenterVertically) {
                        Column(Modifier.weight(1f)) {
                            Text(r.second, fontSize = 15.sp, fontWeight = FontWeight.Bold, color = C.ink)
                            Text(r.third, fontSize = 12.5.sp, color = C.mute)
                        }
                        Text(if (ok) "已开" else "去打开", fontSize = 13.sp, fontWeight = FontWeight.Bold, color = if (ok) C.green else C.ink)
                        if (!ok) I(Ic.chevron, 16.dp, C.faint)
                    }
                }
            }
        }

        if (log.isNotEmpty()) {
            Label("最近的操作")
            val fmt = remember { SimpleDateFormat("M-d HH:mm", Locale.getDefault()) }
            Card {
                log.forEachIndexed { i, it ->
                    if (i > 0) HorizontalDivider(Modifier.padding(horizontal = 16.dp), color = C.line)
                    Row(Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 10.dp), verticalAlignment = Alignment.CenterVertically,
                        horizontalArrangement = Arrangement.spacedBy(10.dp)) {
                        Column(Modifier.weight(1f)) {
                            Text(it.what, fontSize = 14.sp, fontWeight = FontWeight.Bold, color = if (it.ok) C.ink else C.red,
                                maxLines = 1, overflow = TextOverflow.Ellipsis)
                            Text(it.by, fontSize = 12.sp, color = C.mute, maxLines = 1, overflow = TextOverflow.Ellipsis)
                        }
                        Text(fmt.format(Date(it.time)), fontSize = 12.sp, color = C.faint)
                    }
                }
            }
        }
        Spacer(Modifier.height(4.dp))
    }
}
