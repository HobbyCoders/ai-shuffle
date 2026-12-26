package com.hobbycoders.aishuffle.ui

import android.content.Intent
import android.os.Bundle
import android.view.Gravity
import android.view.View
import android.widget.LinearLayout
import androidx.lifecycle.lifecycleScope
import com.hobbycoders.aishuffle.account.AccountRepository
import com.hobbycoders.aishuffle.account.WorkerEnrollment
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch

/**
 * The only screen before the first chat. Signed out: sign in, or link a worker directly.
 * Signed in without a worker: how to link the first one, watching the account until it
 * appears. As soon as there is a worker, chat opens on it.
 */
class WelcomeActivity : NativeScreen() {
    private var watching: Job? = null

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        navigation(back = false)
    }

    override fun onResume() {
        super.onResume()
        val repo = AccountRepository(this)
        val signedIn = repo.store.session() != null
        val route = LaunchRoute.decide(signedIn, WorkerConnections.paired(this))
        if (route is LaunchRoute.Chat || route is LaunchRoute.Choose) return leave()
        content.removeAllViews(); status.text = ""
        // The page fills the screen, so this pushes the words and actions down to the thumb.
        content.addView(View(this), LinearLayout.LayoutParams(1, 0, 1f))
        content.addView(WeaveLine(this), LinearLayout.LayoutParams(dp(96), dp(20)).apply { bottomMargin = dp(28) })
        if (signedIn) firstWorker(repo) else welcome()
        intent.getStringExtra(LaunchActivity.EXTRA_NOTICE)?.let { status.text = it; intent.removeExtra(LaunchActivity.EXTRA_NOTICE) }
    }

    override fun onPause() { watching?.cancel(); super.onPause() }

    private fun words(title: String, message: String) {
        content.addView(Look.pageTitle(this, title), LinearLayout.LayoutParams(-1, -2))
        content.addView(Look.text(this, message, 17f, muted = true).apply { setPadding(0, dp(12), 0, dp(20)) }, LinearLayout.LayoutParams(-1, -2))
    }

    private fun welcome() {
        words("Welcome to Shuffle", "Sign in to bring your workers to this phone, or link one directly.")
        button("Sign in") { account("login") }
        row("Create account") { account("create") }
        row("Link a worker with a code") { startActivity(ShellNavigation.addWorker(this)) }
        row("Use another device") { account("pair") }
        quiet("Try the offline demo", 12) { startActivity(Intent(this, OfflineDemoActivity::class.java)) }
        quiet("Delete account") { openAccountDeletion() }
    }

    private fun quiet(label: String, top: Int = 0, action: () -> Unit) {
        content.addView(Look.text(this, label, 15f, muted = true).apply {
            gravity = Gravity.CENTER; minHeight = dp(48)
            Look.pressable(this)
            setOnClickListener { action() }
        }, LinearLayout.LayoutParams(-1, -2).apply { topMargin = dp(top) })
    }

    private fun firstWorker(repo: AccountRepository) {
        words("Link your first worker", "On the computer that runs Shuffle, open Settings → Devices → Shuffle account and choose Sign in. Use this same account, and chat opens here by itself.")
        button("Enter its code") { startActivity(ShellNavigation.addWorker(this)) }
        if (repo.store.session()?.profileComplete != true) row("Choose your username") { account("profile_setup") }
        row("This phone") { startActivity(ShellNavigation.thisPhone(this)) }
        watching = lifecycleScope.launch {
            var waited = 0
            while (true) {
                var retry = true
                try { repo.sync() }
                catch (e: CancellationException) { throw e }
                // Offline, or the worker is not ready yet: the next look finds out.
                catch (e: Exception) { if (signInExpired(e)) return@launch; retry = WorkerEnrollment.retryable(e) }
                val workers = WorkerConnections.paired(this@WelcomeActivity)
                // Listed, but its new address may take a moment to answer this phone. After that, choose by hand.
                val connecting = workers.isNotEmpty() && workers.all { it.needsAccountAuthorization }
                if (workers.isNotEmpty() && (!connecting || !retry || ++waited > CONNECT_LOOKS)) { leave(); return@launch }
                if (connecting) status.text = "Found ${workers[0].name}. Connecting…"
                delay(if (connecting) CONNECT_MS else LOOK_MS)
            }
        }
    }

    private fun account(mode: String) { startActivity(Intent(this, AccountActivity::class.java).putExtra("mode", mode)) }
    private fun leave() { startActivity(ShellNavigation.restart(this)); finish() }

    private companion object {
        const val LOOK_MS = 10_000L
        const val CONNECT_MS = 2_500L
        const val CONNECT_LOOKS = 24
    }
}
