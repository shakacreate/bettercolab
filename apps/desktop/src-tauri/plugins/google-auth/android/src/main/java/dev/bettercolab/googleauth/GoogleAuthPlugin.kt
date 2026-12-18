package dev.bettercolab.googleauth

import android.app.Activity
import android.content.Intent
import android.net.Uri
import androidx.activity.result.ActivityResult
import androidx.activity.result.IntentSenderRequest
import app.tauri.annotation.ActivityCallback
import app.tauri.annotation.Command
import app.tauri.annotation.InvokeArg
import app.tauri.annotation.TauriPlugin
import app.tauri.plugin.Invoke
import app.tauri.plugin.JSObject
import app.tauri.plugin.Plugin
import com.google.android.gms.auth.api.identity.AuthorizationRequest
import com.google.android.gms.auth.api.identity.AuthorizationResult
import com.google.android.gms.auth.api.identity.Identity
import com.google.android.gms.common.ConnectionResult
import com.google.android.gms.common.GoogleApiAvailability
import com.google.android.gms.common.api.ApiException
import com.google.android.gms.common.api.CommonStatusCodes
import com.google.android.gms.common.api.Scope

@InvokeArg
class GrantArgs {
    var interactive: Boolean = false
    var scopes: List<String> = emptyList()
}
@InvokeArg
class BrowserArgs { var url: String = "" }
@InvokeArg
class BindingArgs { var value: String = "" }

@TauriPlugin
class GoogleAuthPlugin(private val activity: Activity) : Plugin(activity) {
    private val vault = BindingVault(activity)
    private val allowedHosts = setOf(
        "accounts.google.com", "drive.google.com", "docs.google.com", "colab.research.google.com"
    )
    private val cliScope = "https://www.googleapis.com/auth/colaboratory"

    @Command
    fun grant(invoke: Invoke) {
        val args = invoke.parseArgs(GrantArgs::class.java)
        val scopes = args.scopes.distinct()
        if (!scopes.contains(cliScope) || scopes.size > 12 ||
            scopes.any { it !in setOf("openid", "profile", "email") &&
                !it.startsWith("https://www.googleapis.com/auth/") }) {
            invoke.reject("BC_SCOPE")
            return
        }
        activity.runOnUiThread {
            try {
                if (GoogleApiAvailability.getInstance().isGooglePlayServicesAvailable(activity) !=
                    ConnectionResult.SUCCESS) {
                    invoke.reject("BC_PLAY")
                    return@runOnUiThread
                }
                val builder = AuthorizationRequest.builder()
                    .setRequestedScopes(scopes.map { Scope(it) })
                if (args.interactive) {
                    builder.setPrompt(AuthorizationRequest.Prompt.SELECT_ACCOUNT)
                }
                Identity.getAuthorizationClient(activity).authorize(builder.build())
                    .addOnSuccessListener { response ->
                        if (response.hasResolution()) {
                            val pending = response.pendingIntent
                            if (!args.interactive || pending == null) {
                                invoke.reject("BC_INTERACTION")
                            } else {
                                try {
                                    startIntentSenderForResult(invoke,
                                        IntentSenderRequest.Builder(pending.intentSender).build(), "afterConsent")
                                } catch (_: Exception) { invoke.reject("BC_PLAY") }
                            }
                        } else {
                            complete(invoke, response)
                        }
                    }.addOnFailureListener { fail(invoke, it) }
            } catch (e: Exception) { fail(invoke, e) }
        }
    }

    @ActivityCallback
    private fun afterConsent(invoke: Invoke, result: ActivityResult) {
        if (result.resultCode != Activity.RESULT_OK || result.data == null) {
            invoke.reject("BC_CANCELLED")
            return
        }
        try {
            complete(invoke, Identity.getAuthorizationClient(activity)
                .getAuthorizationResultFromIntent(result.data))
        } catch (e: Exception) { fail(invoke, e) }
    }

    private fun complete(invoke: Invoke, grant: AuthorizationResult) {
        val requested = invoke.parseArgs(GrantArgs::class.java).scopes.map(::canonicalScope)
        val granted = grant.grantedScopes.map(::canonicalScope).toSet()
        val token = grant.accessToken
        if (token.isNullOrBlank() || !granted.containsAll(requested)) {
            invoke.reject("BC_SCOPE")
            return
        }
        // Reuse cap, not a claim that every token lives for this interval.
        val lifetime = grant.tokenResponseParams?.getString("expires_in")?.toLongOrNull()
        val reuse = (lifetime ?: 60L).coerceAtMost(300L)
        if (reuse <= 30) { invoke.reject("BC_INTERACTION"); return }
        invoke.resolve(JSObject().apply { put("accessToken", token); put("reuseSeconds", reuse) })
    }

    private fun canonicalScope(s: String): String = when (s) {
        "https://www.googleapis.com/auth/userinfo.email" -> "email"
        "https://www.googleapis.com/auth/userinfo.profile" -> "profile"
        else -> s
    }

    private fun fail(invoke: Invoke, error: Exception) {
        // Do not relay provider error payloads, tokens, or account identifiers.
        invoke.reject(when ((error as? ApiException)?.statusCode) {
            CommonStatusCodes.CANCELED -> "BC_CANCELLED"
            CommonStatusCodes.NETWORK_ERROR, CommonStatusCodes.TIMEOUT -> "BC_NETWORK"
            CommonStatusCodes.DEVELOPER_ERROR -> "BC_REGISTRATION"
            CommonStatusCodes.SIGN_IN_REQUIRED, CommonStatusCodes.RESOLUTION_REQUIRED -> "BC_INTERACTION"
            else -> "BC_GOOGLE"
        })
    }

    @Command
    fun browse(invoke: Invoke) {
        val uri = Uri.parse(invoke.parseArgs(BrowserArgs::class.java).url)
        if (uri.scheme != "https" || uri.host !in allowedHosts || uri.userInfo != null ||
            uri.port != -1 || uri.toString().any { it.code < 32 }) {
            invoke.reject("BC_INVALID_URL")
            return
        }
        activity.runOnUiThread {
            try {
                activity.startActivity(Intent(Intent.ACTION_VIEW, uri).addCategory(Intent.CATEGORY_BROWSABLE))
                invoke.resolve()
            } catch (_: Exception) { invoke.reject("BC_BROWSER") }
        }
    }

    @Command
    fun readBinding(invoke: Invoke) {
        try {
            val stored = vault.read()
            invoke.resolve(JSObject().apply { if (stored != null) put("value", stored) })
        } catch (_: Exception) { invoke.reject("BC_STORAGE") }
    }

    @Command
    fun writeBinding(invoke: Invoke) {
        try {
            vault.write(invoke.parseArgs(BindingArgs::class.java).value)
            invoke.resolve()
        } catch (_: Exception) { invoke.reject("BC_STORAGE") }
    }

    @Command
    fun forgetBinding(invoke: Invoke) {
        try { vault.clear(); invoke.resolve() }
        catch (_: Exception) { invoke.reject("BC_STORAGE") }
    }
}
