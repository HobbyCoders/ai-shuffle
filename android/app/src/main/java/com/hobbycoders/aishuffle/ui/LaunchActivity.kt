package com.hobbycoders.aishuffle.ui

import android.content.Intent
import android.os.Bundle
import androidx.appcompat.app.AppCompatActivity
import androidx.lifecycle.lifecycleScope
import com.hobbycoders.aishuffle.account.AccountRepository
import com.hobbycoders.aishuffle.model.Server
import kotlinx.coroutines.launch

/** Where a launch goes. Pure, so every case has a unit test. */
internal sealed class LaunchRoute {
    /** Nothing saved and nobody signed in. */
    object Welcome : LaunchRoute()
    /** Signed in, and the account has no worker yet. */
    object FirstWorker : LaunchRoute()
    /** Straight to chat on the last-used worker; chat itself moves on if that one does not answer. */
    data class Chat(val server: Server) : LaunchRoute()
    /** Workers are listed, but this phone has no key for any of them, or only an address it may not use. */
    object Choose : LaunchRoute()

    companion object {
        /** [workers]: those this install may open, most recently used first. */
        fun decide(signedIn: Boolean, workers: List<Server>): LaunchRoute = when {
            workers.isEmpty() -> if (signedIn) FirstWorker else Welcome
            else -> workers.firstOrNull { WorkerFailover.openable(it) }?.let(::Chat) ?: Choose
        }
    }
}

/**
 * The icon. It shows nothing of its own: it decides where to go and is gone before it
 * draws, so the splash runs straight into chat's loading surface (or Welcome).
 *
 * Other apps reach it only through the icon's component (`.ui.ServerListActivity`, the name
 * home screens saved from earlier versions). What they send along is never read: only this
 * app's own restart ([ShellNavigation.restart]) may say something.
 */
class LaunchActivity : AppCompatActivity() {
    private val own get() = intent.component?.className == LaunchActivity::class.java.name

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        // A launcher or store may start the icon's intent on top of a running app: show that instead.
        if (!isTaskRoot && intent.action == Intent.ACTION_MAIN) { finish(); return }
        val repo = AccountRepository(this)
        val expired = repo.store.session() == null && repo.store.hasStoredSession()
        if (expired) lifecycleScope.launch { repo.clearLocal(); go(repo, authExpired = true) }
        else go(repo, own && intent.getBooleanExtra(EXTRA_AUTH_EXPIRED, false))
    }

    private fun go(repo: AccountRepository, authExpired: Boolean) {
        val notice = if (authExpired) EXPIRED_MESSAGE else if (own) intent.getStringExtra(EXTRA_NOTICE) else null
        val signedIn = repo.store.session() != null
        val next = when (val route = LaunchRoute.decide(signedIn, WorkerConnections.paired(this))) {
            is LaunchRoute.Chat -> ShellNavigation.chat(this, route.server, picked = false, notice)
            LaunchRoute.Choose -> ConnectActivity.intent(this).putExtra(EXTRA_NOTICE, notice)
            LaunchRoute.Welcome, LaunchRoute.FirstWorker -> Intent(this, WelcomeActivity::class.java)
                .addFlags(Intent.FLAG_ACTIVITY_NO_ANIMATION).putExtra(EXTRA_NOTICE, notice)
        }
        // Still in the icon's own task: keep it, so the icon returns to it instead of launching again.
        next.flags = Intent.FLAG_ACTIVITY_NO_ANIMATION
        startActivity(next)
        finish()
        @Suppress("DEPRECATION") overridePendingTransition(0, 0)
    }

    companion object {
        const val EXTRA_AUTH_EXPIRED = "auth_expired"
        const val EXTRA_NOTICE = "notice"
        const val EXPIRED_MESSAGE = "Your sign-in expired. Sign in again to restore your workers."
    }
}
