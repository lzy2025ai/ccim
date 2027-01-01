package im.ccim.app.ui

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.lifecycle.compose.LifecycleResumeEffect
import im.ccim.app.Files
import im.ccim.app.Store
import im.ccim.app.Updater
import im.ccim.app.Updater.Phase

/** 放在最外层一次：登录后按天查新版本，从系统设置回来时接着安装。 */
@Composable
fun UpdateHost() {
    val ctx = LocalContext.current
    val signedIn by Store.signedIn.collectAsState()
    LaunchedEffect(signedIn) { if (signedIn) Updater.checkDaily() }
    LifecycleResumeEffect(Unit) {
        Updater.resumed(ctx)
        onPauseOrDispose { }
    }
}

/** 首页顶部：有新版本时一条，不打扰。 */
@Composable
fun UpdateBanner() {
    val rel by Updater.latest.collectAsState()
    val phase by Updater.phase.collectAsState()
    val ctx = LocalContext.current
    val r = rel ?: return
    Row(
        Modifier.fillMaxWidth().clip(RoundedCornerShape(16.dp)).background(C.card).padding(start = 16.dp, end = 10.dp, top = 10.dp, bottom = 10.dp),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(5.dp)) {
            Text(title(r, phase), fontSize = 14.5.sp, fontWeight = FontWeight.Bold, color = C.ink, maxLines = 1, overflow = TextOverflow.Ellipsis)
            when (val p = phase) {
                is Phase.Downloading -> Progress(p)
                is Phase.Failed -> Text(p.message, fontSize = 12.5.sp, color = C.red, maxLines = 2)
                else -> if (r.notes.isNotBlank()) Text(r.notes, fontSize = 12.5.sp, color = C.mute, maxLines = 1, overflow = TextOverflow.Ellipsis)
            }
        }
        if (phase !is Phase.Downloading) {
            Spacer(Modifier.width(10.dp))
            PillButton(action(phase), dark = true) { Updater.upgrade(ctx) }
        }
    }
}

/** 账号面板里：当前版本、检查更新、升级。 */
@Composable
fun UpdateCard() {
    val rel by Updater.latest.collectAsState()
    val phase by Updater.phase.collectAsState()
    val ctx = LocalContext.current
    Card {
        Row(Modifier.fillMaxWidth().padding(start = 16.dp, end = 12.dp, top = 11.dp, bottom = 11.dp), verticalAlignment = Alignment.CenterVertically) {
            Column(Modifier.weight(1f)) {
                Text("版本 ${Updater.currentName}", fontSize = 15.sp, fontWeight = FontWeight.Bold, color = C.ink)
                rel?.let { Text(title(it, phase), fontSize = 12.5.sp, color = C.mute) }
            }
            val r = rel
            when {
                r == null -> PillButton(if (phase is Phase.Checking) "正在检查" else "检查更新", dark = false, enabled = phase !is Phase.Checking) { Updater.check() }
                phase !is Phase.Downloading -> PillButton(action(phase), dark = true) { Updater.upgrade(ctx) }
            }
        }
        val r = rel
        val p = phase
        if (r != null && (p is Phase.Downloading || p is Phase.Failed || r.notes.isNotBlank())) {
            HorizontalDivider(Modifier.padding(horizontal = 16.dp), color = C.line)
            Column(Modifier.padding(horizontal = 16.dp, vertical = 12.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
                when (p) {
                    is Phase.Downloading -> Progress(p)
                    is Phase.Failed -> Text(p.message, fontSize = 13.sp, color = C.red)
                    else -> {}
                }
                if (r.notes.isNotBlank()) Text(r.notes, fontSize = 13.5.sp, color = C.ink, lineHeight = 19.sp)
            }
        }
    }
}

private fun title(r: Updater.Release, phase: Phase) = when (phase) {
    is Phase.Downloading -> "正在下载 ${r.name}"
    is Phase.Ready -> "${r.name} 已下载"
    else -> "有新版本 ${r.name}" + if (r.size > 0) " · ${Files.size(r.size)}" else ""
}

private fun action(phase: Phase) = when (phase) {
    is Phase.Ready -> "安装"
    is Phase.Failed -> "重试"
    else -> "升级"
}

@Composable
private fun Progress(p: Phase.Downloading) {
    val f = if (p.total > 0) (p.done.toFloat() / p.total).coerceIn(0f, 1f) else 0f
    Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(10.dp)) {
        Box(Modifier.weight(1f).height(5.dp).clip(RoundedCornerShape(999.dp)).background(C.track)) {
            Box(Modifier.fillMaxWidth(f).height(5.dp).clip(RoundedCornerShape(999.dp)).background(C.ink))
        }
        Text("${(f * 100).toInt()}%", fontSize = 12.5.sp, fontWeight = FontWeight.Bold, color = C.mute)
    }
}
