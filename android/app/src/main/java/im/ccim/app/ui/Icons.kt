package im.ccim.app.ui

import androidx.compose.foundation.layout.size
import androidx.compose.material3.Icon
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.SolidColor
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.StrokeJoin
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.graphics.vector.addPathNodes
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp

/** 和网页同一套线性图标（24 格，2 粗）。 */
object Ic {
    private fun line(vararg paths: String, width: Float = 2.1f, filled: Set<Int> = emptySet()): ImageVector {
        val b = ImageVector.Builder(defaultWidth = 24.dp, defaultHeight = 24.dp, viewportWidth = 24f, viewportHeight = 24f)
        paths.forEachIndexed { i, d ->
            if (i in filled) b.addPath(addPathNodes(d), fill = SolidColor(Color.Black))
            else b.addPath(addPathNodes(d), stroke = SolidColor(Color.Black), strokeLineWidth = width,
                strokeLineCap = StrokeCap.Round, strokeLineJoin = StrokeJoin.Round)
        }
        return b.build()
    }

    val back = line("M15 5l-7 7 7 7")
    val plus = line("M12 5v14M5 12h14")
    val search = line("M17.5 11a6.5 6.5 0 1 1-13 0a6.5 6.5 0 0 1 13 0zM16 16l4 4")
    val more = line("M5 10.7a1.3 1.3 0 1 1 0 2.6a1.3 1.3 0 0 1 0-2.6zM12 10.7a1.3 1.3 0 1 1 0 2.6a1.3 1.3 0 0 1 0-2.6zM19 10.7a1.3 1.3 0 1 1 0 2.6a1.3 1.3 0 0 1 0-2.6z", filled = setOf(0))
    val mic = line("M12 3.5a3 3 0 0 1 3 3v5a3 3 0 0 1-6 0v-5a3 3 0 0 1 3-3zM5.5 11.5a6.5 6.5 0 0 0 13 0M12 18v2.5")
    val keyboard = line("M4.5 6h15a1.5 1.5 0 0 1 1.5 1.5v9a1.5 1.5 0 0 1-1.5 1.5h-15A1.5 1.5 0 0 1 3 16.5v-9A1.5 1.5 0 0 1 4.5 6zM7 10h.01M10.3 10h.01M13.6 10h.01M17 10h.01M8 14h8", width = 1.9f)
    val up = line("M12 19V5M6 11l6-6 6 6", width = 2.5f)
    val close = line("M6 6l12 12M18 6L6 18")
    val chevron = line("M9 5l7 7-7 7")
    val chat = line("M4 5h16v11H9l-5 4z")
    val file = line("M14 3.5H7a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8.5zM14 3.5v5h5")
    val image = line("M5 4.5h14a1.5 1.5 0 0 1 1.5 1.5v12a1.5 1.5 0 0 1-1.5 1.5H5A1.5 1.5 0 0 1 3.5 18V6A1.5 1.5 0 0 1 5 4.5zM3.5 16l5-5 4 4 2.5-2.5 5 5")
    val check = line("M5 12.5l4.5 4.5L19 7.5", width = 2.5f)
    val chevUp = line("M6 15l6-6 6 6")
    val down = line("M6 9l6 6 6-6")
    val folder = line("M3.5 7a1.5 1.5 0 0 1 1.5-1.5h4.2l2 2.2H19a1.5 1.5 0 0 1 1.5 1.5v8.3a1.5 1.5 0 0 1-1.5 1.5H5a1.5 1.5 0 0 1-1.5-1.5z")
    val computer = line("M4.5 5.5h15a1 1 0 0 1 1 1v9a1 1 0 0 1-1 1h-15a1 1 0 0 1-1-1v-9a1 1 0 0 1 1-1zM8.5 20h7M12 16.5V20")
    val laptop = line("M6.3 5h11.4a1.8 1.8 0 0 1 1.8 1.8v6.9a1.8 1.8 0 0 1-1.8 1.8H6.3a1.8 1.8 0 0 1-1.8-1.8V6.8A1.8 1.8 0 0 1 6.3 5zM2.5 19h19", width = 1.8f)
    val monitor = line("M5 4h14a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2zM8 20h8M12 16v4", width = 1.8f)
    val server = line("M5 4.5h14a1.5 1.5 0 0 1 1.5 1.5v3a1.5 1.5 0 0 1-1.5 1.5H5A1.5 1.5 0 0 1 3.5 9V6A1.5 1.5 0 0 1 5 4.5zM5 13.5h14a1.5 1.5 0 0 1 1.5 1.5v3a1.5 1.5 0 0 1-1.5 1.5H5A1.5 1.5 0 0 1 3.5 18v-3A1.5 1.5 0 0 1 5 13.5zM7 7.5h.01M7 16.5h.01", width = 1.8f)
    val bot = line("M12 4.5a7.5 7.5 0 1 1 0 15a7.5 7.5 0 0 1 0-15zM9.5 11v1.5M14.5 11v1.5M9 15.5c1.6 1.2 4.4 1.2 6 0")
}

@Composable
fun I(v: ImageVector, size: Dp = 22.dp, tint: Color = C.ink, modifier: Modifier = Modifier) =
    Icon(v, null, modifier.size(size), tint = tint)
