package im.ccim.app

import java.io.File
import java.io.InputStream

/** 模拟器里没有真麦克风：调试版里放一个 files/mic.pcm（16kHz 单声道 16 位），录音时就从它读。 */
object FakeMic {
    fun open(): InputStream? = App.ctx.getExternalFilesDir(null)?.let { File(it, "mic.pcm") }?.takeIf { it.exists() }?.inputStream()
}
