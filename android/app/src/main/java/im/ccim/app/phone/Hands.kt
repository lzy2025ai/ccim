package im.ccim.app.phone

import android.accessibilityservice.AccessibilityService
import android.accessibilityservice.GestureDescription
import android.content.ClipData
import android.content.ClipboardManager
import android.graphics.Bitmap
import android.graphics.Path
import android.graphics.Rect
import android.os.Build
import android.os.Bundle
import android.util.Base64
import android.view.Display
import android.view.accessibility.AccessibilityEvent
import android.view.accessibility.AccessibilityNodeInfo
import android.view.accessibility.AccessibilityWindowInfo
import kotlinx.coroutines.suspendCancellableCoroutine
import java.io.ByteArrayOutputStream
import kotlin.coroutines.resume

/**
 * 无障碍服务：给电脑上的 Agent 看屏幕（元素 + 截图）、点、滑、输入。用户在系统设置里打开后才有实例。
 * 坐标对外一律是截图坐标（长边缩到 SHOT_MAX），这里乘 scale 换成真实像素。
 */
class Hands : AccessibilityService() {
    override fun onServiceConnected() { me = this }
    override fun onAccessibilityEvent(event: AccessibilityEvent?) {}
    override fun onInterrupt() {}
    override fun onDestroy() { if (me === this) me = null; super.onDestroy() }
    override fun onUnbind(intent: android.content.Intent?): Boolean { if (me === this) me = null; return super.onUnbind(intent) }

    class Elem(val node: AccessibilityNodeInfo, val rect: Rect)

    /** 上一次 look 的元素：编号 → 节点，tap / type 用编号时查这里。 */
    private var last: List<Elem> = emptyList()

    fun screenSize(): Pair<Int, Int> {
        val m = resources.displayMetrics
        val wm = getSystemService(android.view.WindowManager::class.java)
        if (Build.VERSION.SDK_INT >= 30) {
            val b = wm.currentWindowMetrics.bounds
            return b.width() to b.height()
        }
        return m.widthPixels to m.heightPixels
    }

    fun scale(): Double {
        val (w, h) = screenSize()
        val long = maxOf(w, h)
        return if (long > SHOT_MAX) long.toDouble() / SHOT_MAX else 1.0
    }

    fun foreground(): String? = runCatching { rootInActiveWindow?.packageName?.toString() }.getOrNull()

    /** 收集屏幕上有意义的元素：有文字、描述，或者能点、能输入、能滚动的。 */
    fun elements(): List<Elem> {
        val out = mutableListOf<Elem>()
        val roots = runCatching {
            windows.sortedByDescending { it.layer }.filter { it.type != AccessibilityWindowInfo.TYPE_ACCESSIBILITY_OVERLAY }.mapNotNull { it.root }
        }.getOrNull().orEmpty().ifEmpty { listOfNotNull(rootInActiveWindow) }
        val (sw, sh) = screenSize()
        val screen = Rect(0, 0, sw, sh)
        for (r in roots) walk(r, out, screen, 0)
        last = out
        return out
    }

    private fun walk(n: AccessibilityNodeInfo, out: MutableList<Elem>, screen: Rect, depth: Int) {
        if (out.size >= MAX_ELEMS || depth > 60) return
        if (!n.isVisibleToUser) return
        val r = Rect().also { n.getBoundsInScreen(it) }
        if (!r.intersect(screen) || r.width() <= 1 || r.height() <= 1) return
        val text = n.text?.toString()?.trim().orEmpty()
        val desc = n.contentDescription?.toString()?.trim().orEmpty()
        if (text.isNotEmpty() || desc.isNotEmpty() || n.isClickable || n.isEditable || n.isScrollable || n.isCheckable || n.isLongClickable) {
            out.add(Elem(n, r))
        }
        for (i in 0 until n.childCount) {
            val c = runCatching { n.getChild(i) }.getOrNull() ?: continue
            walk(c, out, screen, depth + 1)
        }
    }

    fun describe(list: List<Elem>, s: Double): List<Map<String, Any?>> = list.mapIndexed { i, e ->
        val n = e.node
        mapOf(
            "i" to i,
            "text" to n.text?.toString()?.take(200)?.ifBlank { null },
            "desc" to n.contentDescription?.toString()?.take(200)?.ifBlank { null },
            "id" to n.viewIdResourceName?.substringAfter(":id/")?.ifBlank { null },
            "cls" to n.className?.toString()?.substringAfterLast('.'),
            "bounds" to listOf((e.rect.left / s).toInt(), (e.rect.top / s).toInt(), (e.rect.right / s).toInt(), (e.rect.bottom / s).toInt()),
            "click" to (n.isClickable || n.isLongClickable),
            "edit" to n.isEditable,
            "scroll" to n.isScrollable,
            "checked" to if (n.isCheckable) n.isChecked else null,
        ).filterValues { it != null && it != false }
    }

    fun byIndex(i: Int): Elem? = last.getOrNull(i)

    fun byText(t: String): Elem? {
        val list = elements()
        return list.firstOrNull { (it.node.text?.toString() ?: "") == t || (it.node.contentDescription?.toString() ?: "") == t }
            ?: list.firstOrNull { (it.node.text?.toString() ?: "").contains(t, true) || (it.node.contentDescription?.toString() ?: "").contains(t, true) }
    }

    /** 截图，长边缩到 SHOT_MAX，JPEG base64。截不了返回 (null, 原因)。 */
    suspend fun shot(): Pair<String?, String?> {
        if (Build.VERSION.SDK_INT < 30) return null to "安卓 11 以下不能截图，只能看屏幕上的元素"
        return suspendCancellableCoroutine { cont ->
            takeScreenshot(Display.DEFAULT_DISPLAY, mainExecutor, object : TakeScreenshotCallback {
                override fun onSuccess(r: ScreenshotResult) {
                    val out = runCatching {
                        val hw = Bitmap.wrapHardwareBuffer(r.hardwareBuffer, r.colorSpace) ?: error("截图为空")
                        val bmp = hw.copy(Bitmap.Config.ARGB_8888, false)
                        hw.recycle(); r.hardwareBuffer.close()
                        val s = scale()
                        val small = if (s > 1.0) Bitmap.createScaledBitmap(bmp, (bmp.width / s).toInt(), (bmp.height / s).toInt(), true) else bmp
                        val b = ByteArrayOutputStream()
                        small.compress(Bitmap.CompressFormat.JPEG, 70, b)
                        Base64.encodeToString(b.toByteArray(), Base64.NO_WRAP)
                    }
                    if (cont.isActive) cont.resume(out.getOrNull() to out.exceptionOrNull()?.message)
                }
                override fun onFailure(code: Int) {
                    val why = when (code) {
                        ERROR_TAKE_SCREENSHOT_INTERVAL_TIME_SHORT -> "截图太频繁了，等一秒再试"
                        ERROR_TAKE_SCREENSHOT_SECURE_WINDOW -> "当前页面不允许截图（比如密码、支付页面）"
                        else -> "截图失败（$code）"
                    }
                    if (cont.isActive) cont.resume(null to why)
                }
            })
        }
    }

    suspend fun gesture(path: Path, ms: Long): Boolean = suspendCancellableCoroutine { cont ->
        val g = GestureDescription.Builder().addStroke(GestureDescription.StrokeDescription(path, 0, ms.coerceIn(1, 60_000))).build()
        val ok = dispatchGesture(g, object : GestureResultCallback() {
            override fun onCompleted(d: GestureDescription?) { if (cont.isActive) cont.resume(true) }
            override fun onCancelled(d: GestureDescription?) { if (cont.isActive) cont.resume(false) }
        }, null)
        if (!ok && cont.isActive) cont.resume(false)
    }

    suspend fun tapAt(x: Float, y: Float, long: Boolean): Boolean =
        gesture(Path().apply { moveTo(x, y); lineTo(x + 0.5f, y + 0.5f) }, if (long) 700 else 60)

    suspend fun swipe(x1: Float, y1: Float, x2: Float, y2: Float, ms: Long): Boolean =
        gesture(Path().apply { moveTo(x1, y1); lineTo(x2, y2) }, ms)

    /** 点一个元素：能点的（或它往上能点的父节点）用点击动作，不行就在中心点按。 */
    suspend fun tapElem(e: Elem, long: Boolean): Boolean {
        var n: AccessibilityNodeInfo? = e.node
        val act = if (long) AccessibilityNodeInfo.ACTION_LONG_CLICK else AccessibilityNodeInfo.ACTION_CLICK
        var hops = 0
        while (n != null && hops < 4) {
            if ((if (long) n.isLongClickable else n.isClickable) && n.isEnabled && n.performAction(act)) return true
            n = n.parent; hops++
        }
        return tapAt(e.rect.exactCenterX(), e.rect.exactCenterY(), long)
    }

    fun focusedInput(): AccessibilityNodeInfo? =
        runCatching { rootInActiveWindow?.findFocus(AccessibilityNodeInfo.FOCUS_INPUT) }.getOrNull()

    /** 往输入框里写字：先 SET_TEXT，不行就用剪贴板粘贴。 */
    fun typeInto(n: AccessibilityNodeInfo, text: String): Boolean {
        val args = Bundle().apply { putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, text) }
        if (n.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, args)) return true
        val cm = getSystemService(ClipboardManager::class.java)
        cm.setPrimaryClip(ClipData.newPlainText("ccim", text))
        return n.performAction(AccessibilityNodeInfo.ACTION_PASTE)
    }

    fun enter(n: AccessibilityNodeInfo?): Boolean {
        if (Build.VERSION.SDK_INT >= 30 && n != null) {
            if (n.performAction(AccessibilityNodeInfo.AccessibilityAction.ACTION_IME_ENTER.id)) return true
        }
        return false
    }

    companion object {
        const val SHOT_MAX = 1280
        const val MAX_ELEMS = 200
        @Volatile var me: Hands? = null
    }
}
