package im.ccim.app

import android.content.Context
import android.content.SharedPreferences
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.doubleOrNull
import kotlinx.serialization.json.jsonObject
import okhttp3.Cookie
import okhttp3.CookieJar
import okhttp3.HttpUrl
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody
import okhttp3.RequestBody.Companion.toRequestBody
import okio.BufferedSink
import okio.source
import java.io.IOException
import java.io.InputStream
import java.net.URLEncoder
import java.util.concurrent.TimeUnit

val JSON = Json { ignoreUnknownKeys = true; isLenient = true }

// ---- JSON 取值 ----
fun JsonElement?.obj(): JsonObject? = this as? JsonObject
fun JsonElement?.arr(): JsonArray? = this as? JsonArray
fun JsonObject?.s(k: String): String? = (this?.get(k) as? JsonPrimitive)?.takeIf { it !is JsonNull }?.contentOrNull
fun JsonObject?.b(k: String): Boolean = (this?.get(k) as? JsonPrimitive)?.booleanOrNull ?: false
fun JsonObject?.d(k: String): Double? = (this?.get(k) as? JsonPrimitive)?.doubleOrNull
fun JsonObject?.o(k: String): JsonObject? = this?.get(k) as? JsonObject
fun JsonObject?.a(k: String): JsonArray = (this?.get(k) as? JsonArray) ?: JsonArray(emptyList())
fun JsonObject?.has(k: String): Boolean = this?.get(k).let { it != null && it !is JsonNull }

fun jobj(vararg pairs: Pair<String, Any?>): JsonObject = JsonObject(pairs.associate { (k, v) -> k to toJson(v) })
fun toJson(v: Any?): JsonElement = when (v) {
    null -> JsonNull
    is JsonElement -> v
    is String -> JsonPrimitive(v)
    is Number -> JsonPrimitive(v)
    is Boolean -> JsonPrimitive(v)
    is Map<*, *> -> JsonObject(v.entries.associate { it.key.toString() to toJson(it.value) })
    is List<*> -> JsonArray(v.map { toJson(it) })
    else -> JsonPrimitive(v.toString())
}

class ApiError(val status: Int, message: String, val needCode: Boolean = false) : IOException(message)

/** 和网页同一套接口：服务器总控登录后转给电脑；也能直接连电脑上的平台。 */
object Api {
    private lateinit var prefs: SharedPreferences
    private val jar = Jar()

    private var cacheRoot: java.io.File? = null

    /** 带磁盘缓存：电脑上的文件回 ETag，再打开同一个文件只问一句变没变，没变不重新下载（经服务器转一手很慢）。 */
    val http: OkHttpClient by lazy {
        OkHttpClient.Builder().cookieJar(jar)
            .connectTimeout(15, TimeUnit.SECONDS).readTimeout(90, TimeUnit.SECONDS).writeTimeout(90, TimeUnit.SECONDS)
            .apply { cacheRoot?.let { cache(okhttp3.Cache(java.io.File(it, "http"), 300L shl 20)) } }
            .build()
    }
    /** 推送流：服务器每 15 秒发一次保活，45 秒没动静就当断了重连。 */
    val stream: OkHttpClient by lazy { http.newBuilder().readTimeout(45, TimeUnit.SECONDS).build() }
    /** 小请求（查更新）：整次 15 秒没完就算失败，不让用户干等。 */
    private val quick: OkHttpClient by lazy { http.newBuilder().callTimeout(15, TimeUnit.SECONDS).build() }

    /** 说话时一块块传的：网络不好时早点放弃，改成最后整段重传。 */
    private val voiceHttp: OkHttpClient by lazy {
        http.newBuilder().connectTimeout(8, TimeUnit.SECONDS).readTimeout(20, TimeUnit.SECONDS).writeTimeout(15, TimeUnit.SECONDS).build()
    }

    fun init(ctx: Context) {
        cacheRoot = ctx.cacheDir
        prefs = ctx.getSharedPreferences("api", Context.MODE_PRIVATE)
        jar.load()
    }

    var server: String
        get() = prefs.getString("server", null) ?: BuildConfig.DEFAULT_SERVER
        set(v) = prefs.edit().putString("server", v.trim().trimEnd('/')).apply()

    var account: String
        get() = prefs.getString("account", "") ?: ""
        set(v) = prefs.edit().putString("account", v).apply()

    /** 选了哪台电脑；空的话用服务器给这个账号的默认那台。 */
    var machine: String?
        get() = prefs.getString("machine", null)
        set(v) = prefs.edit().putString("machine", v).apply()

    private var device: String?
        get() = prefs.getString("device", null)
        set(v) = prefs.edit().putString("device", v).apply()

    val loggedIn: Boolean get() = server.isNotBlank() && prefs.getBoolean("logged_in", false)

    fun url(path: String, query: Map<String, String?> = emptyMap()): String {
        val q = query.filterValues { it != null }.entries.joinToString("&") { (k, v) -> k + "=" + enc(v!!) }
        return server + path + if (q.isEmpty()) "" else "?$q"
    }

    fun enc(s: String): String = URLEncoder.encode(s, "UTF-8").replace("+", "%20")

    fun avatarUrl(name: String?): String? = name?.takeIf { it.isNotBlank() }?.let { "$server/avatars/$it.webp" }

    /** 图片、文件直接用地址取（Cookie 登录），经服务器时带上是哪台电脑的。 */
    fun fileUrl(chat: String, path: String, machine: String? = null): String =
        url("/api/file", mapOf("chat" to chat, "path" to path, "machine" to (machine ?: this.machine)))

    private fun Request.Builder.common(machine: String?): Request.Builder {
        header("X-CCIM", "1")
        (machine ?: this@Api.machine)?.let { header("X-Machine", it) }
        return this
    }

    suspend fun get(path: String, query: Map<String, String?> = emptyMap(), machine: String? = null, quick: Boolean = false): JsonObject =
        call(Request.Builder().url(url(path, query)).common(machine).get().build(), client = if (quick) this.quick else http)

    suspend fun post(path: String, body: JsonObject = JsonObject(emptyMap()), machine: String? = null): JsonObject =
        call(Request.Builder().url(url(path)).common(machine)
            .post(body.toString().toRequestBody("application/json".toMediaType())).build())

    suspend fun upload(name: String, size: Long, open: () -> InputStream, machine: String? = null): JsonObject {
        val body = object : RequestBody() {
            override fun contentType() = "application/octet-stream".toMediaType()
            override fun contentLength() = size
            override fun writeTo(sink: BufferedSink) { open().source().use { sink.writeAll(it) } }
        }
        return call(Request.Builder().url(url("/api/upload")).common(machine).header("X-Name", enc(name)).post(body).build())
    }

    suspend fun transcribe(pcm: ByteArray, machine: String? = null): JsonObject =
        call(Request.Builder().url(url("/api/voice/transcribe")).common(machine)
            .post(pcm.toRequestBody("application/octet-stream".toMediaType())).build())

    /** 边说边识别：seq 从 0 数起，同一块重发电脑不会重复收。 */
    suspend fun voiceChunk(sid: String, seq: Int, final: Boolean, pcm: ByteArray, machine: String? = null): JsonObject =
        call(Request.Builder().url(url("/api/voice/chunk", mapOf("sid" to sid, "seq" to "$seq", "final" to if (final) "1" else "0"))).common(machine)
            .post(pcm.toRequestBody("application/octet-stream".toMediaType())).build(), client = voiceHttp)

    fun download(chat: String, path: String, machine: String? = null): okhttp3.Response =
        http.newCall(Request.Builder().url(fileUrl(chat, path, machine)).common(machine).build()).execute()

    private suspend fun call(req: Request, retried: Boolean = false, client: OkHttpClient = http): JsonObject = withContext(Dispatchers.IO) {
        client.newCall(req).execute().use { r ->
            val text = r.body?.string().orEmpty()
            val data = runCatching { JSON.parseToJsonElement(text).jsonObject }.getOrNull() ?: JsonObject(emptyMap())
            if (r.code == 401 && !req.url.encodedPath.startsWith("/auth/") && !retried && resume()) {
                return@withContext call(req, true, client)
            }
            if (!r.isSuccessful) {
                if (r.code == 401 && !req.url.encodedPath.startsWith("/auth/")) {
                    prefs.edit().putBoolean("logged_in", false).apply()
                    Store.signedOut()
                }
                throw ApiError(r.code, data.s("error") ?: "出错了（${r.code}）", data.b("need_code"))
            }
            data
        }
    }

    /** 登录过期了：用记住这台设备时拿到的令牌换一个新的登录。 */
    private fun resume(): Boolean {
        val dev = device ?: return false
        return runCatching {
            val req = Request.Builder().url(url("/auth/resume")).header("X-CCIM", "1")
                .post(jobj("device" to dev).toString().toRequestBody("application/json".toMediaType())).build()
            http.newCall(req).execute().use { it.isSuccessful }
        }.getOrDefault(false)
    }

    suspend fun login(server: String, name: String, password: String, code: String?, remember: Boolean) {
        this.server = server
        val body = jobj("name" to name.ifBlank { null }, "password" to password, "code" to code?.ifBlank { null },
            "remember" to remember, "device" to device)
        val r = call(Request.Builder().url(url("/auth/login")).header("X-CCIM", "1")
            .post(body.toString().toRequestBody("application/json".toMediaType())).build())
        r.s("device")?.let { device = it }
        account = name
        prefs.edit().putBoolean("logged_in", true).apply()
    }

    suspend fun logout() {
        runCatching { post("/auth/logout", jobj("device" to device)) }
        device = null
        machine = null
        jar.clear()
        prefs.edit().putBoolean("logged_in", false).apply()
    }

    /** 登录用的 Cookie 存在本机，App 重开不用重新登录。 */
    private class Jar : CookieJar {
        private val cookies = mutableListOf<Cookie>()

        @Synchronized
        override fun saveFromResponse(url: HttpUrl, cookies: List<Cookie>) {
            for (c in cookies) {
                this.cookies.removeAll { it.name == c.name && it.path == c.path && it.domain == c.domain }
                if (c.expiresAt > System.currentTimeMillis()) this.cookies.add(c)
            }
            save()
        }

        @Synchronized
        override fun loadForRequest(url: HttpUrl): List<Cookie> {
            val now = System.currentTimeMillis()
            cookies.removeAll { it.expiresAt <= now }
            return cookies.filter { it.matches(url) }
        }

        @Synchronized
        fun clear() { cookies.clear(); save() }

        private fun save() {
            val lines = cookies.map { c ->
                jobj("n" to c.name, "v" to c.value, "d" to c.domain, "p" to c.path, "e" to c.expiresAt,
                    "s" to c.secure, "h" to c.httpOnly, "o" to c.hostOnly).toString()
            }
            prefs.edit().putString("cookies", JsonArray(lines.map { JsonPrimitive(it) }).toString()).apply()
        }

        @Synchronized
        fun load() {
            val raw = prefs.getString("cookies", null) ?: return
            runCatching {
                JSON.parseToJsonElement(raw).arr()?.forEach { e ->
                    val o = JSON.parseToJsonElement((e as JsonPrimitive).content).jsonObject
                    val b = Cookie.Builder().name(o.s("n")!!).value(o.s("v")!!).path(o.s("p") ?: "/")
                        .expiresAt(o.d("e")!!.toLong())
                    if (o.b("o")) b.hostOnlyDomain(o.s("d")!!) else b.domain(o.s("d")!!)
                    if (o.b("s")) b.secure()
                    if (o.b("h")) b.httpOnly()
                    cookies.add(b.build())
                }
            }
        }
    }

    fun validServer(s: String): Boolean = s.trim().trimEnd('/').toHttpUrlOrNull()?.let { it.scheme == "https" || it.scheme == "http" } == true
}
