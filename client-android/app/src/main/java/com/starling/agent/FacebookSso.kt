package com.starling.agent

import androidx.activity.ComponentActivity
import com.facebook.CallbackManager
import com.facebook.FacebookCallback
import com.facebook.FacebookException
import com.facebook.login.LoginManager
import com.facebook.login.LoginResult
import kotlin.coroutines.resume
import kotlin.coroutines.resumeWithException
import kotlin.coroutines.suspendCoroutine

/**
 * Wraps the Facebook Login SDK so a connect flow reads as a single suspend
 * call. The SDK prefers native SSO (handing the handshake to the installed
 * Facebook app) and falls back to a Chrome Custom Tab; either way it returns
 * an authorization code, which is all this app forwards to the server.
 *
 * The scopes requested here mirror what the server expects. The server, not
 * the device, exchanges the code for tokens using the app secret.
 */
class FacebookSso(private val activity: ComponentActivity) {

    private val callbackManager = CallbackManager.Factory.create()

    private val scopes = listOf(
        "pages_show_list",
        "pages_manage_posts",
        "pages_manage_engagement",
        "pages_read_engagement",
    )

    /** Returns the authorization code, or throws on cancel/error. */
    suspend fun connect(): String = suspendCoroutine { cont ->
        val manager = LoginManager.getInstance()
        manager.registerCallback(
            callbackManager,
            object : FacebookCallback<LoginResult> {
                override fun onSuccess(result: LoginResult) {
                    val code = result.authenticationToken?.token
                        ?: result.accessToken.token
                    cont.resume(code)
                }

                override fun onCancel() {
                    cont.resumeWithException(SsoCancelled())
                }

                override fun onError(error: FacebookException) {
                    cont.resumeWithException(error)
                }
            },
        )
        // codeChallenge flow: request a code the server can exchange.
        manager.logInWithReadPermissions(activity, callbackManager, scopes)
    }

    fun handleActivityResult(requestCode: Int, resultCode: Int, data: android.content.Intent?) {
        callbackManager.onActivityResult(requestCode, resultCode, data)
    }

    class SsoCancelled : Exception("Facebook login was cancelled")
}
