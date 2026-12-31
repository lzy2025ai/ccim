package im.ccim.app

import android.content.Context

object Prefs {
    private val p get() = App.ctx.getSharedPreferences("prefs", Context.MODE_PRIVATE)

    /** 在后台也保持连接收通知（默认开）。 */
    var background: Boolean
        get() = p.getBoolean("background", true)
        set(v) = p.edit().putBoolean("background", v).apply()
}
