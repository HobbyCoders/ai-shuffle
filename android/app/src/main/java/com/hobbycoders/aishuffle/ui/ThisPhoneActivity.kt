package com.hobbycoders.aishuffle.ui

import android.content.Intent
import android.os.Bundle
import android.view.View
import android.widget.ScrollView
import androidx.activity.OnBackPressedCallback
import com.hobbycoders.aishuffle.R
import com.hobbycoders.aishuffle.account.AccountRepository
import com.hobbycoders.aishuffle.account.AccountSession
import com.hobbycoders.aishuffle.account.HubClient
import com.hobbycoders.aishuffle.data.ServerStore
import com.hobbycoders.aishuffle.model.Server
import com.hobbycoders.aishuffle.tools.DeviceToolsRuntime
import com.hobbycoders.aishuffle.tools.ToolsPreferences

/**
 * Everything that belongs to this phone and not to a worker: its account, the workers it
 * is linked to, phone tools, and the app itself. The page can only open it (at a
 * [PhoneSection]); every change here is made by hand.
 */
class ThisPhoneActivity : NativeScreen() {
    private lateinit var repo: AccountRepository
    private val workers by lazy { WorkerRows(this) }
    private val sections = mutableMapOf<PhoneSection, View>()
    private var target = PhoneSection.TOP

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        repo = AccountRepository(this)
        if (savedInstanceState == null) receive(intent)
        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                // The chat under this page closed with its worker: on to another one, or Welcome.
                if (isTaskRoot) startActivity(ShellNavigation.restart(this@ThisPhoneActivity))
                finish()
            }
        })
    }
    override fun onNewIntent(intent: Intent) { super.onNewIntent(intent); setIntent(intent); receive(intent) }
    private fun receive(intent: Intent) { target = PhoneSection.of(intent.getStringExtra(EXTRA_SECTION)) }

    override fun onResume() {
        super.onResume()
        render()
        intent.getStringExtra(LaunchActivity.EXTRA_NOTICE)?.let { status.text = it; intent.removeExtra(LaunchActivity.EXTRA_NOTICE) }
        // Account is the first section, so it opens with the page's title in view.
        sections[target]?.takeIf { target != PhoneSection.ACCOUNT }?.let { view ->
            val scroll = findViewById<ScrollView>(R.id.screenScroll)
            scroll.post { scroll.scrollTo(0, view.top) }
        }
        target = PhoneSection.TOP
        com.hobbycoders.aishuffle.push.PushRegistration.schedule(this)
        ServerStore.get(this).selectedToolsServer()?.let { DeviceToolsRuntime.attach(this, it) }
    }
    override fun onStop() { workers.stop(); super.onStop() }

    private fun render() {
        val session = repo.store.session()
        heading("This phone")
        sections[PhoneSection.ACCOUNT] = section("Account")
        if (session != null) {
            row(session.username, if (session.profileComplete == true) "Edit username" else "Finish choosing your username") {
                account(if (session.profileComplete == true) "profile_edit" else "profile_setup")
            }
            row("Trusted devices") { account("devices") }
            row("Add a trusted device") { account("grant") }
        } else {
            row("Sign in", "Brings your workers to every device") { account("login") }
            row("Create account") { account("create") }
            row("Use another device") { account("pair") }
        }
        sections[PhoneSection.WORKERS] = section("Workers")
        workers.show(WorkerConnections.paired(this)) { worker -> row(worker.name, WorkerRows.address(worker)) { options(worker, session) } }
        row("Add worker") { startActivity(ShellNavigation.addWorker(this)) }
        if (session != null) row("Refresh workers") { runWork("Refreshing…") { try { repo.sync() } finally { render() }; status.text = "Workers are up to date." } }
        sections[PhoneSection.TOOLS] = section("Tools")
        row("Phone tools", "App control, timers and permissions", if (ToolsPreferences(this).enabled) "On" else "Off") {
            startActivity(Intent(this, ToolSettingsActivity::class.java))
        }
        section("App")
        row("Offline demo", "Sample conversations, no worker needed") { startActivity(Intent(this, OfflineDemoActivity::class.java)) }
        row("Version and release notes", value = runCatching { packageManager.getPackageInfo(packageName, 0).versionName }.getOrNull()) {
            openLink("https://github.com/HobbyCoders/ai-shuffle/releases/tag/android-latest", "Install a browser to open the release notes.")
        }
        // Google Play requires a way to delete the account here, and a public page when signed out.
        row("Delete account") {
            if (session != null) account("delete") else openAccountDeletion()
        }
        if (session != null) row("Sign out", danger = true) { signOut(session) }
    }

    private fun options(worker: Server, session: AccountSession?) = sheet {
        title(worker.name)
        note(if (worker.accountId == null) "Linked to this phone only." else "From your Shuffle account.")
        if (worker.needsAccountAuthorization) row("Authorize this phone") {
            runWork("Authorizing ${worker.name}…") {
                try { open(WorkerConnections.authorize(this@ThisPhoneActivity, worker)) } finally { if (!isFinishing) render() }
            }
        } else {
            row("Open chat") { open(worker) }
            row("Phone tools", "Let this worker use this phone") {
                startActivity(Intent(this@ThisPhoneActivity, ToolSettingsActivity::class.java).putExtra("server_id", worker.id))
            }
            if (worker.accountId != null) row("Reconnect", "With a one-time repair code") {
                startActivity(Intent(this@ThisPhoneActivity, WorkerRepairActivity::class.java).putExtra(ChatActivity.EXTRA_SERVER_ID, worker.id))
            }
        }
        if (session != null && worker.accountId == null) row("Share with account") {
            confirm("Share ${worker.name}?", "Devices signed in as ${session.username} will be able to connect to ${worker.host}.", "Share") {
                runWork("Sharing…") { repo.link(worker); repo.sync(); render(); status.text = "Worker linked to your account." }
            }
        }
        row(if (worker.accountId != null) "Remove from account" else "Remove from this phone", danger = true) { remove(worker) }
    }

    private fun open(worker: Server) { startActivity(ShellNavigation.chat(this, worker, picked = true)); finish() }

    private fun remove(worker: Server) {
        val shared = worker.accountId != null
        confirm("Remove ${worker.name}?", if (shared)
            "This removes ${worker.name} from your account on all devices and revokes its account access and managed remote connection. Direct pairings stay saved. To restore it, sign in again on that worker."
            else "This removes its saved connection from this phone. The worker keeps running.", "Remove", danger = true) {
            runWork("Removing…") {
                val cleanupPending = repo.remove(worker)
                DeviceToolsRuntime.stop()
                render()
                status.text = when {
                    cleanupPending -> "Worker removed from your account. Remote connection cleanup is still pending."
                    shared -> "Worker removed from your account."
                    else -> "Worker removed from this phone."
                }
            }
        }
    }

    private fun signOut(session: AccountSession) = confirm("Sign out?",
        "This removes your account connections from this phone. Direct worker connections stay saved. If you’re offline, revoke this device from another trusted device too.",
        "Sign out", danger = true) {
        runWork("Signing out…") {
            repo.clearLocal(forgetInstall = true)
            try { HubClient.call(session.hub, "/v1/sessions/current", "DELETE", token = session.token) }
            catch (e: kotlinx.coroutines.CancellationException) { throw e }
            catch (_: Exception) { /* Local sign-out already completed. */ }
            startActivity(ShellNavigation.restart(this))
            finish()
        }
    }

    private fun account(mode: String) { startActivity(Intent(this, AccountActivity::class.java).putExtra("mode", mode)) }

    companion object { const val EXTRA_SECTION = "section" }
}
