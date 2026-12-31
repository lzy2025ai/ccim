package im.ccim.app.phone

import android.content.Context
import android.os.Build
import android.provider.Settings
import android.util.Base64
import im.ccim.app.Api
import im.ccim.app.App
import im.ccim.app.JSON
import im.ccim.app.LiveService
import im.ccim.app.a
import im.ccim.app.jobj
import im.ccim.app.obj
import im.ccim.app.s
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.jsonObject
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import java.io.ByteArrayOutputStream
import java.io.IOException
import java.security.MessageDigest
import java.security.SecureRandom
import java.util.concurrent.TimeUnit
import java.util.zip.GZIPOutputStream
import javax.crypto.Mac
import javax.crypto.spec.SecretKeySpec

/**
 * 这台手机作为一台设备接入总控（#1086）：和电脑上的 ccim join 一样，配对码换一把密钥，之后主动长轮询总控取活，
 * 做完交回去；每个请求、回应都用密钥签名。总控转来的只有 /api/phone/act（电脑上 Agent 的 phone 工具）。
 */
object Peer {
    enum class State { OFF, CONNECTING, ONLINE }

    val state = MutableStateFlow(State.OFF)
    val hubName = MutableStateFlow("")
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private var loop: Job? = null
    private val prefs get() = App.ctx.getSharedPreferences("phone", Context.MODE_PRIVATE)

    private val http: OkHttpClient by lazy {
        OkHttpClient.Builder().connectTimeout(15, TimeUnit.SECONDS).readTimeout(45, TimeUnit.SECONDS)
            .writeTimeout(120, TimeUnit.SECONDS).build()
    }

    val paired: Boolean get() = !prefs.getString("key", null).isNullOrBlank()
    private val id: String get() = prefs.getString("id", null) ?: ("p" + hex(6)).also { prefs.edit().putString("id", it).apply() }
    private val key: String get() = prefs.getString("key", "") ?: ""
    private val url: String get() = prefs.getString("url", null) ?: Api.server

    fun init() {
        hubName.value = prefs.getString("hub_name", "") ?: ""
        if (paired) start()
    }

    /** 好认的设备名：用户在系统里起的名字，没有就用厂商 + 型号。 */
    fun deviceName(): String {
        val r = App.ctx.contentResolver
        val n = runCatching { Settings.Global.getString(r, "device_name") }.getOrNull()
            ?: runCatching { Settings.Secure.getString(r, "bluetooth_name") }.getOrNull()
        if (!n.isNullOrBlank()) return n.take(40)
        val m = Build.MODEL ?: "安卓手机"
        val brand = Build.MANUFACTURER?.replaceFirstChar { it.uppercase() } ?: ""
        return (if (m.startsWith(brand, true)) m else "$brand $m").trim().take(40)
    }

    /** 打开开关：向已登录的总控要配对码，再用它配对。出错抛出给界面显示。 */
    suspend fun pair() {
        val code = Api.post("/api/peers/code").s("code") ?: throw IOException("没拿到配对码")
        val server = Api.server
        val body = jobj("code" to code, "id" to id, "name" to deviceName(), "kind" to "phone").toString()
        val r = withContext(Dispatchers.IO) {
            http.newCall(Request.Builder().url("$server/peer/pair")
                .post(body.toRequestBody("application/json".toMediaType())).build()).execute().use { resp ->
                val text = resp.body?.string().orEmpty()
                val o = runCatching { JSON.parseToJsonElement(text).jsonObject }.getOrNull()
                if (!resp.isSuccessful) throw IOException(o.s("error") ?: "接入失败（${resp.code}）")
                o ?: throw IOException("接入失败")
            }
        }
        val k = r.s("key") ?: throw IOException("接入失败")
        prefs.edit().putString("key", k).putString("url", server).putString("hub_name", r.s("hub_name") ?: "")
            .putString("hub_id", r.s("hub_id")).apply()
        hubName.value = r.s("hub_name") ?: ""
        start()
    }

    /** 关掉开关：告诉总控移除这台，不管成不成功都清掉本地的。 */
    suspend fun unpair() {
        stopLoop()
        if (paired) withContext(Dispatchers.IO) { runCatching { signed("/peer/leave", ByteArray(0), emptyMap(), 15) } }
        forget()
    }

    private fun forget() {
        prefs.edit().remove("key").remove("url").remove("hub_name").remove("hub_id").apply()
        hubName.value = ""
        state.value = State.OFF
        LiveService.refresh(App.ctx)
    }

    @Synchronized
    fun start() {
        if (loop?.isActive == true || !paired) return
        state.value = State.CONNECTING
        LiveService.refresh(App.ctx)
        loop = scope.launch { poll() }
    }

    @Synchronized
    private fun stopLoop() {
        loop?.cancel(); loop = null
    }

    private suspend fun poll() {
        var fails = 0
        var denied = 0
        while (scope.isActive && paired) {
            try {
                val body = jobj("name" to deviceName(), "protocol" to 1).toString().toByteArray()
                val (status, _, data) = signed("/peer/poll", body, emptyMap(), 40)
                // 连续几次都不认才当被移除了：偶尔一次可能是手机时间不准、请求重放检查之类
                if (status == 401) { if (++denied >= 3) { forget(); return }; throw IOException("总控不认") }
                if (status != 200) throw IOException("总控回应 $status")
                state.value = State.ONLINE
                fails = 0
                denied = 0
                val msg = JSON.parseToJsonElement(String(data)).jsonObject
                msg.a("msgs").forEach { m ->
                    val o = m.obj() ?: return@forEach
                    if (o.s("kind") == "req") scope.launch { serve(o) }
                }
            } catch (e: kotlinx.coroutines.CancellationException) {
                throw e
            } catch (e: Exception) {
                fails++
                if (fails >= 2) state.value = State.CONNECTING
                delay(minOf(3_000L * fails, 15_000L))
            }
        }
    }

    private suspend fun serve(m: JsonObject) {
        val rid = m.s("rid") ?: return
        val path = m.s("path") ?: "/"
        val raw = runCatching { Base64.decode(m.s("body") ?: "", Base64.DEFAULT) }.getOrDefault(ByteArray(0))
        val (status, out) = try {
            when {
                path.startsWith("/api/state") -> 200 to JsonObject(emptyMap())
                path == "/api/phone/act" && m.s("method") == "POST" -> {
                    val args = runCatching { JSON.parseToJsonElement(String(raw)).jsonObject }.getOrElse { JsonObject(emptyMap()) }
                    Actions.run(args)
                }
                else -> 404 to jobj("error" to "这台手机不支持这个操作")
            }
        } catch (e: Exception) {
            500 to jobj("error" to "出错了：${e.message ?: e.javaClass.simpleName}")
        }
        var data = out.toString().toByteArray()
        val h = mutableMapOf("X-Rid" to rid, "X-Status" to status.toString(), "X-Ctype" to "application/json")
        if (data.size > 4096) {
            data = ByteArrayOutputStream().also { b -> GZIPOutputStream(b).use { it.write(data) } }.toByteArray()
            h["X-Enc"] = "gzip"
        }
        runCatching { signed("/peer/reply", data, h, 120) }
    }

    /** 签名后发给总控，校验回应的签名。返回 (状态码, 回应头, 回应体)。 */
    private suspend fun signed(path: String, body: ByteArray, headers: Map<String, String>, timeout: Long): Triple<Int, okhttp3.Headers, ByteArray> =
        withContext(Dispatchers.IO) {
            val ts = (System.currentTimeMillis() / 1000).toString()
            val nonce = hex(16)
            val k = key
            val req = Request.Builder().url(url + path)
                .header("X-Node", id).header("X-Ts", ts).header("X-Nonce", nonce)
                .header("X-Sig", sign(k, "POST", path, ts, nonce, sha256(body)))
                .apply { headers.forEach { (a, b) -> header(a, b) } }
                .post(body.toRequestBody("application/json".toMediaType())).build()
            val client = http.newBuilder().readTimeout(timeout, TimeUnit.SECONDS).build()
            client.newCall(req).execute().use { r ->
                val data = r.body?.bytes() ?: ByteArray(0)
                if (r.code != 401) {
                    val ok = MessageDigest.isEqual((r.header("X-Sig") ?: "").toByteArray(),
                        sign(k, "resp", nonce, r.code.toString(), sha256(data)).toByteArray())
                    if (!ok) throw IOException("总控的回应签名不对")
                }
                Triple(r.code, r.headers, data)
            }
        }

    private fun sign(key: String, vararg parts: String): String {
        val mac = Mac.getInstance("HmacSHA256")
        mac.init(SecretKeySpec(key.toByteArray(), "HmacSHA256"))
        return mac.doFinal(parts.joinToString("\n").toByteArray()).toHex()
    }

    private fun sha256(b: ByteArray) = MessageDigest.getInstance("SHA-256").digest(b).toHex()
    private fun ByteArray.toHex() = joinToString("") { "%02x".format(it) }
    private fun hex(n: Int) = ByteArray(n).also { SecureRandom().nextBytes(it) }.toHex()
}
