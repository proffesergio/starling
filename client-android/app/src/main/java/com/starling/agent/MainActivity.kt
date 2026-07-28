package com.starling.agent

import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Text
import androidx.compose.material3.TopAppBar
import androidx.compose.runtime.Composable
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.unit.dp
import com.starling.agent.data.TokenStore
import com.starling.agent.net.Interaction
import com.starling.agent.net.ServiceLocator
import kotlinx.coroutines.launch

class MainActivity : ComponentActivity() {

    private lateinit var sso: FacebookSso
    private lateinit var vm: AgentViewModel

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        sso = FacebookSso(this)
        val tokenStore = TokenStore(applicationContext)
        val api = ServiceLocator.api(tokenStore)
        vm = AgentViewModel(api, tokenStore)

        setContent {
            MaterialTheme {
                val state by vm.state.collectAsState()
                val scope = rememberCoroutineScope()
                Scaffold(
                    topBar = {
                        @OptIn(ExperimentalMaterial3Api::class)
                        TopAppBar(title = { Text("Starling") })
                    },
                ) { pad ->
                    Column(Modifier.padding(pad).fillMaxSize().padding(16.dp)) {
                        state.error?.let { Text(it, color = MaterialTheme.colorScheme.error) }
                        state.notice?.let { Text(it, color = MaterialTheme.colorScheme.primary) }

                        if (!state.authed) {
                            LoginScreen(onLogin = vm::login, loading = state.loading)
                        } else {
                            HomeScreen(
                                inbox = state.inbox,
                                onConnect = {
                                    scope.launch {
                                        runCatching { sso.connect() }
                                            .onSuccess { vm.exchangeCode(it) }
                                    }
                                },
                                onReply = vm::reply,
                                onRefresh = vm::refresh,
                                onLogout = vm::logout,
                            )
                        }
                    }
                }
            }
        }
    }

    @Deprecated("Deprecated in Java")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: android.content.Intent?) {
        super.onActivityResult(requestCode, resultCode, data)
        sso.handleActivityResult(requestCode, resultCode, data)
    }
}

@Composable
private fun LoginScreen(onLogin: (String, String, String) -> Unit, loading: Boolean) {
    var tenant by remember { mutableStateOf("") }
    var email by remember { mutableStateOf("") }
    var password by remember { mutableStateOf("") }
    Column(verticalArrangement = Arrangement.spacedBy(12.dp)) {
        OutlinedTextField(tenant, { tenant = it }, label = { Text("Tenant") },
            modifier = Modifier.fillMaxWidth())
        OutlinedTextField(email, { email = it }, label = { Text("Email") },
            modifier = Modifier.fillMaxWidth())
        OutlinedTextField(password, { password = it }, label = { Text("Password") },
            visualTransformation = PasswordVisualTransformation(),
            modifier = Modifier.fillMaxWidth())
        Button(
            onClick = { onLogin(tenant, email, password) },
            enabled = !loading,
            modifier = Modifier.fillMaxWidth(),
        ) { Text(if (loading) "Signing in…" else "Sign in") }
    }
}

@Composable
private fun HomeScreen(
    inbox: List<Interaction>,
    onConnect: () -> Unit,
    onReply: (String, String) -> Unit,
    onRefresh: () -> Unit,
    onLogout: () -> Unit,
) {
    Column(verticalArrangement = Arrangement.spacedBy(12.dp)) {
        Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            Button(onClick = onConnect) { Text("Connect a page") }
            OutlinedButton(onClick = onRefresh) { Text("Refresh") }
            OutlinedButton(onClick = onLogout) { Text("Sign out") }
        }
        Text("Unreplied (${inbox.size})", style = MaterialTheme.typography.titleMedium)
        LazyColumn(verticalArrangement = Arrangement.spacedBy(8.dp)) {
            items(inbox, key = { it.interactionId }) { item ->
                InboxRow(item, onReply)
            }
        }
    }
}

@Composable
private fun InboxRow(item: Interaction, onReply: (String, String) -> Unit) {
    var draft by remember { mutableStateOf("") }
    Card(Modifier.fillMaxWidth()) {
        Column(Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
            Text(item.authorName, style = MaterialTheme.typography.titleSmall)
            Text(item.messageContent)
            Text(item.profileName, style = MaterialTheme.typography.labelSmall)
            OutlinedTextField(draft, { draft = it }, label = { Text("Reply") },
                modifier = Modifier.fillMaxWidth())
            Button(
                onClick = { onReply(item.interactionId, draft); draft = "" },
                enabled = draft.isNotBlank(),
            ) { Text("Send reply") }
        }
    }
}
