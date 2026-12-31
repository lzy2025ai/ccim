package im.ccim.app

import android.content.Intent
import android.net.Uri
import android.os.Build
import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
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
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import coil3.compose.AsyncImage
import im.ccim.app.ui.AgentGrid
import im.ccim.app.ui.BasePicker
import im.ccim.app.ui.C
import im.ccim.app.ui.Card
import im.ccim.app.ui.CcimTheme
import im.ccim.app.ui.ChatAvatar
import im.ccim.app.ui.Field
import im.ccim.app.ui.I
import im.ccim.app.ui.Ic
import im.ccim.app.ui.Label
import im.ccim.app.ui.PillButton
import im.ccim.app.ui.Sheet
import im.ccim.app.ui.SheetTitle
import im.ccim.app.ui.recentAgents
import im.ccim.app.ui.tap
import kotlinx.coroutines.launch

/** 从别的 App 分享文字、链接、图片、文件进来：选一个 Agent 发过去。 */
class ShareActivity : ComponentActivity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()
        val shared = read(intent)
        setContent { CcimTheme { ShareSheet(shared, onDone = { finish() }) } }
    }

    private fun read(i: Intent): Shared {
        val text = listOfNotNull(i.getStringExtra(Intent.EXTRA_SUBJECT), i.getStringExtra(Intent.EXTRA_TEXT))
            .distinct().joinToString("\n").trim()
        val uris = mutableListOf<Uri>()
        if (i.action == Intent.ACTION_SEND_MULTIPLE) {
            (if (Build.VERSION.SDK_INT >= 33) i.getParcelableArrayListExtra(Intent.EXTRA_STREAM, Uri::class.java)
            else @Suppress("DEPRECATION") i.getParcelableArrayListExtra(Intent.EXTRA_STREAM))?.let { uris.addAll(it) }
        } else {
            (if (Build.VERSION.SDK_INT >= 33) i.getParcelableExtra(Intent.EXTRA_STREAM, Uri::class.java)
            else @Suppress("DEPRECATION") i.getParcelableExtra(Intent.EXTRA_STREAM))?.let { uris.add(it) }
        }
        return Shared(text, uris)
    }
}

data class Shared(val text: String, val uris: List<Uri>)

private sealed interface Target {
    data class ToAgent(val id: String, val name: String) : Target
    data class Temp(val base: String) : Target
    data class ToChat(val row: ChatRow) : Target
}

@Composable
private fun ShareSheet(shared: Shared, onDone: () -> Unit) {
    val ctx = LocalContext.current
    val signedIn by Store.signedIn.collectAsState()
    val bases by Store.readyBases.collectAsState()
    val chats by Store.chats.collectAsState()
    var note by remember { mutableStateOf("") }
    var target by remember { mutableStateOf<Target?>(null) }
    var pickChat by remember { mutableStateOf(false) }
    var sending by remember { mutableStateOf(false) }
    val scope = rememberCoroutineScope()
    LaunchedEffect(signedIn) { if (signedIn && Store.agents.value.isEmpty()) Store.refresh(full = true) }

    fun send() {
        val t = target ?: return
        sending = true
        scope.launch {
            try {
                val machine = (t as? Target.ToChat)?.row?.machine
                val files = shared.uris.map { Files.upload(ctx, it, machine) }
                val text = listOf(note.trim(), shared.text).filter { it.isNotBlank() }.joinToString("\n\n")
                val chat = when (t) {
                    is Target.ToAgent -> Store.newChat(t.id, null)
                    is Target.Temp -> Store.newChat(null, t.base)
                    is Target.ToChat -> t.row.id
                }
                Store.send(chat, text, files, machine)
                Store.toast.tryEmit("已发送")
                android.widget.Toast.makeText(ctx, "已发给 ccim", android.widget.Toast.LENGTH_SHORT).show()
                onDone()
            } catch (e: Exception) {
                Store.toast.tryEmit(e.message ?: "没发出去")
                android.widget.Toast.makeText(ctx, e.message ?: "没发出去", android.widget.Toast.LENGTH_SHORT).show()
                sending = false
            }
        }
    }

    Box(Modifier.fillMaxSize().background(Color(0x73141311)))
    Sheet(onDone) {
        if (!signedIn) {
            SheetTitle("先登录 ccim")
            PillButton("打开 ccim", dark = true, modifier = Modifier.fillMaxWidth().height(52.dp)) {
                ctx.startActivity(Intent(ctx, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)); onDone()
            }
            return@Sheet
        }
        SheetTitle("交给谁")
        Preview(shared)
        Field(note, { note = it }, "想让它做什么", Modifier.heightIn(min = 74.dp), singleLine = false)
        Label("最近")
        val sel = target
        AgentGrid(recentAgents().take(9), (sel as? Target.ToAgent)?.id, sel is Target.Temp) { a ->
            target = if (a == null) Target.Temp(bases.firstOrNull() ?: "claude") else Target.ToAgent(a.id, a.name)
            pickChat = false
        }
        if (sel is Target.Temp && bases.size > 1) BasePicker(bases, sel.base) { target = Target.Temp(it) }
        Card {
            Row(Modifier.fillMaxWidth().tap { pickChat = !pickChat }.padding(horizontal = 14.dp, vertical = 12.dp),
                verticalAlignment = Alignment.CenterVertically) {
                I(Ic.chat, 22.dp, Color(0xFF55514A))
                Column(Modifier.weight(1f).padding(start = 10.dp)) {
                    Text(if (sel is Target.ToChat) sel.row.title else "发到正在进行的对话", fontSize = 14.5.sp, fontWeight = FontWeight.ExtraBold,
                        maxLines = 1, overflow = TextOverflow.Ellipsis)
                    Text(if (sel is Target.ToChat) "发到这个对话里" else "不选的话开一个新对话", fontSize = 12.5.sp, color = C.mute)
                }
                I(if (pickChat) Ic.down else Ic.chevron, 20.dp, C.faint)
            }
            if (pickChat) chats.take(12).forEach { r ->
                HorizontalDivider(Modifier.padding(horizontal = 14.dp), color = C.line)
                Row(Modifier.fillMaxWidth().tap { target = Target.ToChat(r); pickChat = false }.padding(horizontal = 14.dp, vertical = 10.dp),
                    verticalAlignment = Alignment.CenterVertically) {
                    ChatAvatar(r, size = 30.dp, radius = 9.dp)
                    Text(r.title, Modifier.weight(1f).padding(start = 10.dp), fontSize = 14.5.sp, fontWeight = FontWeight.Bold,
                        maxLines = 1, overflow = TextOverflow.Ellipsis)
                    if ((sel as? Target.ToChat)?.row?.id == r.id) I(Ic.check, 18.dp)
                }
            }
        }
        PillButton(if (sending) "正在发送" else "发送", dark = true, modifier = Modifier.fillMaxWidth().height(52.dp),
            enabled = target != null && !sending) { send() }
    }
}

@Composable
private fun Preview(s: Shared) {
    val ctx = LocalContext.current
    Card {
        Row(Modifier.padding(12.dp), verticalAlignment = Alignment.CenterVertically) {
            val first = s.uris.firstOrNull()
            val image = first != null && ctx.contentResolver.getType(first)?.startsWith("image/") == true
            Box(Modifier.size(52.dp).clip(RoundedCornerShape(12.dp)).background(C.track), contentAlignment = Alignment.Center) {
                if (image) AsyncImage(first, null, Modifier.size(52.dp), contentScale = ContentScale.Crop)
                else I(if (first != null) Ic.file else Ic.chat, 24.dp, C.mute)
            }
            Column(Modifier.weight(1f).padding(start = 12.dp), verticalArrangement = Arrangement.spacedBy(2.dp)) {
                val link = Regex("https?://\\S+").find(s.text)?.value
                val title = when {
                    s.uris.size > 1 -> "${s.uris.size} 个文件"
                    first != null -> Files.info(ctx, first).name
                    else -> s.text.replace(link ?: "\u0000", "").trim().ifBlank { link ?: "" }
                }
                Text(title, fontSize = 14.5.sp, fontWeight = FontWeight.ExtraBold, maxLines = 2, overflow = TextOverflow.Ellipsis)
                val sub = link?.let { Uri.parse(it).host } ?: if (first != null && s.text.isNotBlank()) s.text else null
                sub?.let { Text(it, fontSize = 12.5.sp, color = C.mute, maxLines = 1, overflow = TextOverflow.Ellipsis) }
            }
        }
    }
    Spacer(Modifier.height(0.dp))
}
