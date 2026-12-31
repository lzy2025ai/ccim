package im.ccim.app.ui

import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.interaction.MutableInteractionSource
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ColumnScope
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.RowScope
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.material3.lightColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.animation.core.animateFloat
import androidx.compose.runtime.remember
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.draw.drawBehind
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.Shape
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.em
import androidx.compose.ui.unit.sp

// 和网页同一套颜色（点阵暖灰底、白卡片、黑色强调、黄色只用于「在干活」和角标）
object C {
    val paper = Color(0xFFEFEDE8)
    val dot = Color(0xFFCDC8BE)
    val card = Color.White
    val ink = Color(0xFF1B1B1B)
    val mute = Color(0xFF7A756C)
    val faint = Color(0xFFA8A399)
    val line = Color(0xFFECE9E3)
    val track = Color(0xFFE7E3DB)
    val border = Color(0xFFE2DED6)
    val soft = Color(0xFFF6F4F0)
    val yellow = Color(0xFFFFD234)
    val green = Color(0xFF2E9E5B)
    val red = Color(0xFFC8442E)
    val avatarBg = Color(0xFFF1EEE8)
}

@Composable
fun CcimTheme(content: @Composable () -> Unit) {
    MaterialTheme(
        colorScheme = lightColorScheme(
            primary = C.ink, onPrimary = Color.White, background = C.paper, surface = C.card,
            onSurface = C.ink, onBackground = C.ink, secondary = C.ink, surfaceVariant = C.soft, outline = C.border,
        ),
        content = content,
    )
}

/** 点阵底。 */
fun Modifier.dotted(): Modifier = this.background(C.paper).drawBehind {
    val step = 18.dp.toPx()
    val r = 1.1.dp.toPx()
    var y = step / 2
    while (y < size.height) {
        var x = step / 2
        while (x < size.width) {
            drawCircle(C.dot, r, Offset(x, y))
            x += step
        }
        y += step
    }
}

fun Modifier.tap(onClick: () -> Unit): Modifier = this.clickable(onClick = onClick)

fun Modifier.plainTap(onClick: () -> Unit): Modifier = composedTap(onClick)

private fun Modifier.composedTap(onClick: () -> Unit) = this.then(
    Modifier.clickable(interactionSource = MutableInteractionSource(), indication = null, onClick = onClick)
)

val BigNumber = TextStyle(fontSize = 68.sp, fontWeight = FontWeight.Black, letterSpacing = (-0.045).em, lineHeight = 64.sp)

@Composable
fun Card(modifier: Modifier = Modifier, shape: Shape = RoundedCornerShape(22.dp), content: @Composable ColumnScope.() -> Unit) {
    Column(modifier.fillMaxWidth().clip(shape).background(C.card), content = content)
}

@Composable
fun GroupTitle(text: String) {
    Text(text, Modifier.padding(start = 18.dp, top = 13.dp, bottom = 2.dp), color = C.mute, fontSize = 13.sp, fontWeight = FontWeight.Bold)
}

@Composable
fun PillButton(text: String, dark: Boolean, modifier: Modifier = Modifier, enabled: Boolean = true, onClick: () -> Unit) {
    val shape = RoundedCornerShape(999.dp)
    Box(
        modifier.clip(shape)
            .then(if (dark) Modifier.background(if (enabled) C.ink else C.faint) else Modifier.background(Color.White).border(1.5.dp, C.border, shape))
            .clickable(enabled = enabled, onClick = onClick)
            .padding(PaddingValues(horizontal = 16.dp, vertical = 10.dp)),
        contentAlignment = Alignment.Center,
    ) {
        Text(text, color = if (dark) Color.White else C.ink, fontWeight = FontWeight.Bold, fontSize = 14.sp, maxLines = 1)
    }
}

/** 「在干活」：一个慢慢呼吸的小点加一行字，不铺底色。 */
@Composable
fun BusyChip(text: String, modifier: Modifier = Modifier) {
    Row(modifier, verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(6.dp)) {
        Breathing()
        Text(text, fontSize = 12.5.sp, fontWeight = FontWeight.SemiBold, color = C.mute, maxLines = 1)
    }
}

@Composable
fun Breathing(size: Dp = 7.dp, color: Color = C.green) {
    val t = androidx.compose.animation.core.rememberInfiniteTransition(label = "busy")
    val a by t.animateFloat(0.35f, 1f, androidx.compose.animation.core.infiniteRepeatable(
        androidx.compose.animation.core.tween(900), androidx.compose.animation.core.RepeatMode.Reverse), label = "a")
    Box(Modifier.size(size + 6.dp), contentAlignment = Alignment.Center) {
        Box(Modifier.size(size + 6.dp).clip(CircleShape).background(color.copy(alpha = 0.16f * a)))
        Box(Modifier.size(size).clip(CircleShape).background(color.copy(alpha = a)))
    }
}

@Composable
fun LiveDot(size: Dp = 7.dp, color: Color = C.ink) {
    Box(Modifier.size(size + 5.dp).clip(CircleShape).background(color.copy(alpha = 0.18f)), contentAlignment = Alignment.Center) {
        Box(Modifier.size(size).clip(CircleShape).background(color))
    }
}

@Composable
fun Divided(content: @Composable ColumnScope.() -> Unit) = Column(content = content)

@Composable
fun RowScope.Spacer1() = androidx.compose.foundation.layout.Spacer(Modifier.weight(1f))

@Composable
fun rememberSource() = remember { MutableInteractionSource() }
