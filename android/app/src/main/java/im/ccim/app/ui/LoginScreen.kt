package im.ccim.app.ui

import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.imePadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.systemBarsPadding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.BasicTextField
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.SolidColor
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.text.input.VisualTransformation
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import im.ccim.app.Api
import im.ccim.app.ApiError
import im.ccim.app.Store
import kotlinx.coroutines.launch

@Composable
fun Field(
    value: String, onChange: (String) -> Unit, hint: String, modifier: Modifier = Modifier,
    password: Boolean = false, keyboard: KeyboardType = KeyboardType.Text, singleLine: Boolean = true,
) {
    val shape = RoundedCornerShape(16.dp)
    BasicTextField(
        value, onChange, modifier.fillMaxWidth().clip(shape).background(Color.White).border(1.5.dp, C.border, shape)
            .padding(horizontal = 16.dp, vertical = 14.dp),
        textStyle = TextStyle(fontSize = 16.sp, color = C.ink),
        singleLine = singleLine,
        cursorBrush = SolidColor(C.ink),
        visualTransformation = if (password) PasswordVisualTransformation() else VisualTransformation.None,
        keyboardOptions = KeyboardOptions(keyboardType = if (password) KeyboardType.Password else keyboard),
        decorationBox = { inner ->
            Box {
                if (value.isEmpty()) Text(hint, color = C.faint, fontSize = 16.sp)
                inner()
            }
        },
    )
}

@Composable
fun Check(on: Boolean, text: String, onToggle: () -> Unit) {
    Row(Modifier.plainTap(onToggle).padding(vertical = 4.dp), verticalAlignment = Alignment.CenterVertically) {
        Box(
            Modifier.size(22.dp).clip(RoundedCornerShape(7.dp)).background(if (on) C.ink else Color.White)
                .border(1.5.dp, if (on) C.ink else C.border, RoundedCornerShape(7.dp)),
            contentAlignment = Alignment.Center,
        ) { if (on) I(Ic.check, 15.dp, Color.White) }
        Spacer(Modifier.size(10.dp))
        Text(text, fontSize = 14.5.sp, color = C.ink, fontWeight = FontWeight.SemiBold)
    }
}

@Composable
fun LoginScreen() {
    var server by remember { mutableStateOf(Api.server) }
    var name by remember { mutableStateOf(Api.account) }
    var pw by remember { mutableStateOf("") }
    var code by remember { mutableStateOf("") }
    var needCode by remember { mutableStateOf(false) }
    var remember by remember { mutableStateOf(true) }
    var busy by remember { mutableStateOf(false) }
    var error by remember { mutableStateOf<String?>(null) }
    val scope = rememberCoroutineScope()

    fun submit() {
        if (!Api.validServer(server)) { error = "服务器地址不对"; return }
        if (pw.isEmpty()) { error = "输入密码"; return }
        busy = true; error = null
        scope.launch {
            try {
                Api.login(server, name.trim(), pw, code.takeIf { needCode }, remember)
                Store.clear()
                Store.signedInNow()
            } catch (e: ApiError) {
                if (e.needCode) { needCode = true; error = if (code.isBlank()) null else e.message } else error = e.message
            } catch (e: Exception) {
                error = "连不上服务器"
            } finally {
                busy = false
            }
        }
    }

    Box(Modifier.fillMaxSize().dotted().systemBarsPadding().imePadding()) {
        Column(
            Modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(horizontal = 24.dp),
            verticalArrangement = Arrangement.spacedBy(12.dp),
        ) {
            Spacer(Modifier.height(72.dp))
            Box(Modifier.size(56.dp).clip(RoundedCornerShape(17.dp)).background(C.ink), contentAlignment = Alignment.Center) {
                androidx.compose.foundation.Image(
                    androidx.compose.ui.res.painterResource(im.ccim.app.R.drawable.ic_mark), null, Modifier.size(32.dp),
                )
            }
            Spacer(Modifier.height(4.dp))
            Text("登录 ccim", fontSize = 28.sp, fontWeight = FontWeight.Black, color = C.ink)
            Spacer(Modifier.height(8.dp))
            Field(server, { server = it }, "服务器地址", keyboard = KeyboardType.Uri)
            Field(name, { name = it }, "账号")
            Field(pw, { pw = it }, "密码", password = true)
            if (needCode) Field(code, { code = it.filter(Char::isDigit).take(6) }, "手机验证器上的 6 位动态码", keyboard = KeyboardType.Number)
            Check(remember, "记住这台设备") { remember = !remember }
            error?.let { Text(it, color = C.red, fontSize = 14.sp) }
            Spacer(Modifier.height(4.dp))
            PillButton(if (busy) "正在登录" else "登录", dark = true, modifier = Modifier.fillMaxWidth().height(52.dp), enabled = !busy) { submit() }
        }
    }
}
