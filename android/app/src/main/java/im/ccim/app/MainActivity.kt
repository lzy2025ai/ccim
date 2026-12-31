package im.ccim.app

import android.Manifest
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.BackHandler
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.animation.AnimatedVisibility
import androidx.compose.animation.fadeIn
import androidx.compose.animation.fadeOut
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.navigationBarsPadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.core.content.ContextCompat
import im.ccim.app.ui.AccountSheet
import im.ccim.app.ui.C
import im.ccim.app.ui.CcimTheme
import im.ccim.app.ui.ChatScreen
import im.ccim.app.ui.ListScreen
import im.ccim.app.ui.LoginScreen
import im.ccim.app.ui.NewChatSheet
import kotlinx.coroutines.delay

class MainActivity : ComponentActivity() {
    private val askNotify = registerForActivityResult(ActivityResultContracts.RequestPermission()) { }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()
        setContent { CcimTheme { Root(::afterLogin) } }
        handle(intent)
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        handle(intent)
    }

    /** 从通知点进来：打开那个对话。 */
    private fun handle(i: Intent?) {
        val chat = i?.getStringExtra("chat") ?: return
        i.removeExtra("chat")
        if (Store.signedIn.value) Store.openChat(chat, i.getStringExtra("machine"))
    }

    private fun afterLogin() {
        if (Build.VERSION.SDK_INT >= 33 &&
            ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
            askNotify.launch(Manifest.permission.POST_NOTIFICATIONS)
        }
        if (Prefs.background) LiveService.start(this)
        Live.start()
    }
}

@Composable
private fun Root(afterLogin: () -> Unit) {
    val signedIn by Store.signedIn.collectAsState()
    val open by Store.open.collectAsState()
    var newChat by remember { mutableStateOf(false) }
    var account by remember { mutableStateOf(false) }

    LaunchedEffect(signedIn) { if (signedIn) afterLogin() }

    Box(Modifier.fillMaxSize()) {
        when {
            !signedIn -> LoginScreen()
            open != null -> {
                BackHandler { Store.closeChat(); Store.refresh() }
                ChatScreen(onBack = { Store.closeChat(); Store.refresh() })
            }
            else -> ListScreen(
                onOpen = { Store.openChat(it.id, it.machine) },
                onNew = { newChat = true },
                onAccount = { account = true },
            )
        }
        if (newChat) NewChatSheet(onDismiss = { newChat = false }) { id -> newChat = false; Store.refresh(); Store.openChat(id, null) }
        if (account) AccountSheet(onDismiss = { account = false })
        Toasts(Modifier.align(Alignment.BottomCenter))
    }
}

/** 页面里的轻提示：黑色小条，两秒半后消失。 */
@Composable
fun Toasts(modifier: Modifier) {
    var text by remember { mutableStateOf<String?>(null) }
    LaunchedEffect(Unit) {
        Store.toast.collect { text = it; delay(2500); if (text == it) text = null }
    }
    AnimatedVisibility(text != null, modifier.navigationBarsPadding().padding(bottom = 96.dp), enter = fadeIn(), exit = fadeOut()) {
        Text(
            text ?: "", Modifier.clip(RoundedCornerShape(999.dp)).background(C.ink).padding(horizontal = 18.dp, vertical = 11.dp),
            color = Color.White, fontSize = 14.sp, fontWeight = FontWeight.SemiBold,
        )
    }
}
