package com.hobbycoders.aishuffle.ui

import androidx.lifecycle.lifecycleScope
import com.hobbycoders.aishuffle.R
import com.hobbycoders.aishuffle.account.AccountRepository
import com.hobbycoders.aishuffle.model.Server
import com.hobbycoders.aishuffle.presence.PresenceState
import com.hobbycoders.aishuffle.presence.WorkerPresence
import com.hobbycoders.aishuffle.presence.WorkerPresenceMonitor

/** Rows that name workers and keep saying, in a word, whether each one answers this phone. */
internal class WorkerRows(private val screen: NativeScreen, everyMs: Long = 30_000, private val seen: () -> Unit = {}) {
    private class Shown(val server: Server, val row: Look.Row, var online: Boolean = false, var missed: Boolean = false)
    private val rows = linkedMapOf<String, Shown>()
    private val presence = WorkerPresenceMonitor(screen, screen.lifecycleScope, everyMs, ::update)

    /** The workers that answered last time they were asked. */
    val online: List<Server> get() = rows.values.filter { it.online }.map { it.server }

    fun show(workers: List<Server>, build: (Server) -> Look.Row) {
        presence.stop(); rows.clear()
        for (worker in workers) rows[worker.id] = Shown(worker, build(worker))
        presence.start(workers, AccountRepository(screen).store.session())
    }

    fun ask() {
        presence.stop()
        presence.start(rows.values.map { it.server }, AccountRepository(screen).store.session())
    }

    fun stop() = presence.stop()

    private fun update(server: Server, observed: WorkerPresence) {
        val shown = rows[server.id]?.takeIf { it.server == server } ?: return
        shown.online = observed.state == PresenceState.ONLINE
        if (shown.online) WorkerConnections.answers(server)
        // Seen here to stop answering and then to answer: it is back, whatever failed before.
        if (shown.online && shown.missed) { shown.missed = false; WorkerConnections.recovered(server) }
        else if (!shown.online && observed.observed) shown.missed = true
        val label = label(server, observed)
        if (shown.row.value.text.toString() != label) {
            shown.row.setValue(label)
            shown.row.value.setTextColor(Look.color(screen, if (label == ONLINE) R.color.accent else R.color.slate))
        }
        seen()
    }

    companion object {
        const val ONLINE = "Online"
        /** The address, unless it is the very name shown. Two workers on one host differ only in the port. */
        fun address(server: Server): String? = server.host.takeIf { it != server.name }
        /** The address of a worker that shares its name with another of [workers], where names alone are listed. */
        fun apart(server: Server, workers: List<Server>): String? =
            address(server)?.takeIf { workers.count { it.name == server.name } > 1 }
        fun label(server: Server, observed: WorkerPresence): String = when {
            server.needsAccountAuthorization -> "Not authorized"
            observed.state == PresenceState.ONLINE -> ONLINE
            observed.state == PresenceState.OFFLINE -> "Offline"
            observed.state == PresenceState.UNAVAILABLE -> "Status unavailable"
            observed.observed -> "No answer"
            else -> "Checking…"
        }
    }
}
