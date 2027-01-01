package im.ccim.app

import android.content.Context

object Prefs {
    private val p get() = App.ctx.getSharedPreferences("prefs", Context.MODE_PRIVATE)

    /** 对话页的输入框停在「按住说话」还是打字。 */
    var talk: Boolean
        get() = p.getBoolean("talk", false)
        set(v) = p.edit().putBoolean("talk", v).apply()

    /** 在后台也保持连接收通知（默认开）。 */
    var background: Boolean
        get() = p.getBoolean("background", true)
        set(v) = p.edit().putBoolean("background", v).apply()
}
