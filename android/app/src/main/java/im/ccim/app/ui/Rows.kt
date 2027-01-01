package im.ccim.app.ui

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.defaultMinSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import coil3.compose.AsyncImage
import im.ccim.app.Api
import im.ccim.app.ChatRow
import im.ccim.app.Entry
import im.ccim.app.Store
import im.ccim.app.a
import im.ccim.app.plain
import im.ccim.app.s
import kotlinx.serialization.json.JsonObject
import java.time.LocalDate
import java.time.LocalDateTime
import java.time.format.DateTimeFormatter

@Composable
fun Avatar(avatar: String?, size: Dp = 38.dp, radius: Dp = 12.dp) {
    val url = Api.avatarUrl(avatar)
    Box(Modifier.size(size).clip(RoundedCornerShape(radius)).background(C.avatarBg), contentAlignment = Alignment.Center) {
        if (url != null) AsyncImage(url, null, Modifier.size(size), contentScale = ContentScale.Crop)
        else I(Ic.chat, size * 0.5f, C.mute)
    }
}

@Composable
fun ChatAvatar(row: ChatRow?, agent: String? = row?.agent, size: Dp = 38.dp, radius: Dp = 12.dp) =
    Avatar(Store.agentOf(agent)?.avatar, size, radius)

private val FULL = DateTimeFormatter.ofPattern("yyyy-MM-dd HH:mm:ss")

fun whenText(lastActive: String): String {
    val t = runCatching { LocalDateTime.parse(lastActive, FULL) }.getOrNull() ?: return ""
    val today = LocalDate.now()
    return when {
        t.toLocalDate() == today -> "%02d:%02d".format(t.hour, t.minute)
        t.toLocalDate() == today.minusDays(1) -> "昨天"
        t.year == today.year -> "${t.monthValue}月${t.dayOfMonth}日"
        else -> "${t.year}/${t.monthValue}/${t.dayOfMonth}"
    }
}

fun dayOf(lastActive: String): LocalDate? = runCatching { LocalDateTime.parse(lastActive, FULL).toLocalDate() }.getOrNull()

@Composable
fun ChatRowItem(row: ChatRow, first: Boolean, busyChip: Boolean = true, onClick: () -> Unit) {
    Column(Modifier.fillMaxWidth().tap(onClick)) {
        if (!first) HorizontalDivider(Modifier.padding(start = 66.dp, end = 16.dp), thickness = 1.dp, color = C.line)
        Row(Modifier.padding(horizontal = 16.dp, vertical = 11.dp), verticalAlignment = Alignment.CenterVertically) {
            ChatAvatar(row)
            Spacer(Modifier.width(12.dp))
            Column(Modifier.weight(1f)) {
                Row(verticalAlignment = Alignment.CenterVertically) {
                    if (row.pinned) Text("★ ", color = Color(0xFFE0A800), fontSize = 14.sp)
                    Text(row.title, Modifier.weight(1f), fontWeight = FontWeight.Bold, fontSize = 15.5.sp, maxLines = 1,
                        overflow = TextOverflow.Ellipsis, color = C.ink)
                    Text(whenText(row.lastActive), color = C.faint, fontSize = 12.sp, fontWeight = FontWeight.SemiBold)
                }
                Spacer(Modifier.height(3.dp))
                Row(verticalAlignment = Alignment.CenterVertically) {
                    if (row.busy && busyChip) {
                        BusyChip(listOfNotNull(row.agentName, "在干活").joinToString(" "))
                        Spacer(Modifier.weight(1f))
                    } else if (row.busy) {
                        // 在干活那一组：每行前面一个呼吸的小点
                        Breathing(6.dp)
                        Spacer(Modifier.width(6.dp))
                        Text(subtitle(row), Modifier.weight(1f), color = C.mute, fontSize = 13.5.sp, maxLines = 1, overflow = TextOverflow.Ellipsis)
                    } else {
                        Text(subtitle(row), Modifier.weight(1f), color = C.mute, fontSize = 13.5.sp, maxLines = 1, overflow = TextOverflow.Ellipsis)
                    }
                    if (row.unread && !row.busy) {
                        Spacer(Modifier.width(8.dp))
                        Box(Modifier.size(10.dp).clip(RoundedCornerShape(5.dp)).background(C.red))
                    }
                }
            }
        }
    }
}

private fun subtitle(r: ChatRow): String = when (r.attention) {
    "ask" -> "等你同意"
    else -> r.brief?.takeIf { it.isNotBlank() } ?: r.agentName ?: ""
}

/** 等你审批：卡片内容和按钮，列表和对话页共用。 */
@Composable
fun CardButtons(card: Entry, onPick: (JsonObject) -> Unit) {
    val buttons = card.o.a("buttons").mapNotNull { it as? JsonObject }
    Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
        // 主按钮（同意、允许）放右边，和效果图一致
        val ordered = buttons.sortedBy { if (it.s("style") == "primary") 1 else 0 }
        for (b in ordered) {
            val value = b["value"] as? JsonObject ?: continue
            PillButton(b.s("text") ?: "好", dark = b.s("style") == "primary", modifier = Modifier.weight(1f)) { onPick(value) }
        }
    }
}

@Composable
fun CodeLine(text: String) {
    Text(
        text, Modifier.fillMaxWidth().clip(RoundedCornerShape(11.dp)).background(C.soft).padding(horizontal = 11.dp, vertical = 9.dp),
        fontFamily = FontFamily.Monospace, fontSize = 12.5.sp, lineHeight = 18.sp, color = C.ink,
    )
}

/** 卡片正文里如果是「运行命令：`xxx`」，把命令单独拿出来放在代码框里。 */
fun splitCommand(body: String): Pair<String, String?> {
    val m = Regex("`([^`]+)`").find(body) ?: return plain(body) to null
    val before = plain(body.substring(0, m.range.first)).trimEnd('：', ':', ' ')
    return before to m.groupValues[1]
}

@Composable
fun Badge(n: Int) {
    Box(
        Modifier.defaultMinSize(19.dp, 19.dp).clip(RoundedCornerShape(10.dp)).background(C.ink).padding(horizontal = 5.dp),
        contentAlignment = Alignment.Center,
    ) { Text("$n", color = Color.White, fontSize = 11.sp, fontWeight = FontWeight.ExtraBold) }
}
