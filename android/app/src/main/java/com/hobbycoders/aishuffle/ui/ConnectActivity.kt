package com.hobbycoders.aishuffle.ui

import android.content.Context
import android.content.Intent
import android.os.Bundle
import com.hobbycoders.aishuffle.data.ServerStore
import com.hobbycoders.aishuffle.model.Server
import com.hobbycoders.aishuffle.presence.WorkerPresenceMonitor
import com.hobbycoders.aishuffle.tools.DeviceToolsRuntime

/**
 * Which worker, when chat cannot decide that by itself: none of them answered, this phone
 * has no key for any yet, or the owner asked to choose. Every worker is one tap away.
 *
 * After a failed launch ([EXTRA_SEARCHING]) it keeps looking, at once when the network
 * comes back, and opens the first worker that answers. Opened by hand it only waits.
 */
class ConnectActivity : NativeScreen() {
    private var searching = false
    private var leaving = false
    private val workers by lazy { WorkerRows(this, ASK_AGAIN_MS) { if (searching && !leaving) { content.removeCallbacks(settle); content.postDelayed(settle, SETTLE_MS) } } }
    /** A moment after the first answer, so a more recently used worker can still be the one. */
    private val settle = Runnable { openAnswering() }
    private val network by lazy { NetworkReturn(this) { if (searching) lookAgain() } }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        searching = intent.getBooleanExtra(EXTRA_SEARCHING, false)
        navigation(back = !isTaskRoot)
    }

    override fun onResume() {
        super.onResume()
        leaving = false
        if (!render()) return
        intent.getStringExtra(LaunchActivity.EXTRA_NOTICE)?.let { status.text = it; intent.removeExtra(LaunchActivity.EXTRA_NOTICE) }
        network.start()
        com.hobbycoders.aishuffle.push.PushRegistration.schedule(this)
        ServerStore.get(this).selectedToolsServer()?.let { DeviceToolsRuntime.attach(this, it) }
    }

    override fun onStop() { content.removeCallbacks(settle); network.stop(); workers.stop(); super.onStop() }

    private fun render(): Boolean {
        val saved = WorkerConnections.paired(this)
        if (saved.isEmpty()) { startActivity(ShellNavigation.restart(this)); finish(); return false }
        if (searching) heading("No worker is answering", when {
            WorkerPresenceMonitor.network(this).id == null -> "This phone is offline. Chat opens once it is back online."
            saved.size == 1 -> "${saved[0].name} may be switched off, or on a network this phone can’t reach. Chat opens as soon as it answers."
            else -> "They may be switched off, or on a network this phone can’t reach. Chat opens as soon as one answers."
        })
        else heading("Choose a worker", if (saved.all { it.needsAccountAuthorization })
            "Tap a worker to authorize this phone and open chat there." else "")
        workers.show(saved) { worker -> row(worker.name, WorkerRows.apart(worker, saved)) { choose(worker) } }
        if (searching) button("Try again") { lookAgain() } else gap(20)
        row("Add worker") { startActivity(ShellNavigation.addWorker(this)) }
        row("This phone") { startActivity(ShellNavigation.thisPhone(this)) }
        return true
    }

    private fun lookAgain() {
        WorkerConnections.forgetFailures()
        if (render()) status.text = ""
    }

    private fun openAnswering() {
        if (!searching || leaving || busy) return
        val saved = WorkerConnections.paired(this)
        val target = WorkerConnections.openable(this, workers.online) ?: return
        val expected = saved.firstOrNull()
        open(target, picked = false, notice = expected?.takeIf { it.id != target.id }?.let { "${it.name} isn’t answering. Opened ${target.name}." })
    }

    private fun choose(worker: Server) {
        if (!worker.needsAccountAuthorization) return open(worker, picked = true)
        runWork("Authorizing ${worker.name}…") { open(WorkerConnections.authorize(this, worker), picked = true) }
    }

    private fun open(worker: Server, picked: Boolean, notice: String? = null) {
        if (leaving) return
        leaving = true
        val go = Runnable { if (!isDestroyed) startActivity(ShellNavigation.chat(this, worker, picked, notice)) }
        // The words leave first; chat's loading line then stands alone on the same surface.
        if (!Look.motionAllowed()) go.run()
        else findViewById<android.view.View>(com.hobbycoders.aishuffle.R.id.screenScroll).animate().alpha(0f).setDuration(Look.QUICK_MS).withEndAction(go).start()
    }

    companion object {
        private const val EXTRA_SEARCHING = "searching"
        private const val SETTLE_MS = 700L
        /** Someone is looking at this page and waiting. */
        private const val ASK_AGAIN_MS = 5_000L
        fun intent(context: Context, searching: Boolean = false): Intent = Intent(context, ConnectActivity::class.java)
            .putExtra(EXTRA_SEARCHING, searching).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_NO_ANIMATION)
    }
}
