package com.hobbycoders.aishuffle.ui

import android.content.Context
import android.os.SystemClock
import com.hobbycoders.aishuffle.account.AccountRepository
import com.hobbycoders.aishuffle.account.AccountStore
import com.hobbycoders.aishuffle.account.AccountWorkerSyncFailure
import com.hobbycoders.aishuffle.data.ServerStore
import com.hobbycoders.aishuffle.model.Server
import com.hobbycoders.aishuffle.presence.ProbeResult
import com.hobbycoders.aishuffle.presence.WorkerPresenceMonitor
import com.hobbycoders.aishuffle.presence.WorkerPresenceProbe
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.async
import kotlinx.coroutines.cancelChildren
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.delay
import kotlinx.coroutines.selects.select
import kotlinx.coroutines.withTimeoutOrNull

/** Only connection I/O and Android storage live here; the policy itself is JVM-testable. */
internal object WorkerConnections {
    private val policy = WorkerFailover()
    /** How long the last-used worker has to answer before the others are asked. */
    const val PROMPT_MS = 3_000L
    private const val ANSWER_MS = 2_500L
    /** Once one worker answers, how long a more recently used one may still take. */
    private const val PREFER_MS = 1_500L

    fun paired(context: Context): List<Server> {
        val store = ServerStore.get(context)
        val account = AccountStore(context).session()
        return store.orderedByRecentUse(store.getAll().filter {
            it.accountId == null || (account != null && it.accountId == account.accountId && it.hubUrl == account.hub && it.deviceId == account.deviceId)
        })
    }

    private fun now(context: Context): Long {
        policy.onNetwork(WorkerPresenceMonitor.network(context).id)
        return SystemClock.elapsedRealtime()
    }

    /** The owner tapped Try again: do not hold an earlier failure against any worker. */
    fun forgetFailures() = policy.forget()
    /** [worker] stopped answering and answers again. */
    fun recovered(worker: Server) = policy.recovered(worker)

    /** The most recently used of [online] that may be opened now; null while each is backed off. */
    fun openable(context: Context, online: Collection<Server>, only: Server? = null): Server? {
        val saved = paired(context).filter { ChatSessionOwner(context, it).current() && (only == null || it.id == only.id) }
        return policy.select(saved, online.filter { seen -> saved.any { ChatSessionOwner.sameAuthorization(seen, it) } }.map { it.id }.toSet(), now(context))
    }

    /** Public, bounded, HTTPS probes; never enroll a worker or forward another worker's key. */
    suspend fun reachable(context: Context, failed: Server): Server? {
        policy.failed(failed, now(context))
        return search(context, failed)
    }

    /**
     * [slow] has not answered chat yet. Ask it and the others at the same time: null when it
     * does answer (it is only slow), otherwise the worker to open instead, if there is one.
     */
    suspend fun insteadOf(context: Context, slow: Server): Server? = coroutineScope {
        val others = async { search(context, slow) }
        val answer = withTimeoutOrNull(ANSWER_MS) { WorkerPresenceProbe.check(slow) } ?: ProbeResult.UNREACHABLE
        if (answer != ProbeResult.UNREACHABLE) { others.cancel(); return@coroutineScope null }
        others.await()?.also { policy.failed(slow, now(context)) }
    }

    /** Gets this phone its key for a worker of the signed-in account that has not issued one yet. */
    suspend fun authorize(context: Context, worker: Server): Server {
        try { AccountRepository(context).sync(worker.hubServerId) } catch (_: AccountWorkerSyncFailure) { /* Said below, about this worker. */ }
        return paired(context).firstOrNull { it.id == worker.id && !it.needsAccountAuthorization }
            ?: error("${worker.name} did not authorize this phone. Check that it is running, then try again.")
    }

    private suspend fun search(context: Context, excluding: Server): Server? {
        val candidates = policy.candidates(paired(context).filter { ChatSessionOwner(context, it).current() }, now(context), excluding)
        val online = coroutineScope {
            val answered = CompletableDeferred<Unit>()
            val probes = candidates.map { candidate ->
                candidate to async {
                    (withTimeoutOrNull(8_000) { WorkerPresenceProbe.check(candidate) } ?: ProbeResult.UNREACHABLE)
                        .also { if (it == ProbeResult.ONLINE) answered.complete(Unit) }
                }
            }
            val enough = async { answered.await(); delay(PREFER_MS) }
            var found: Server? = null
            for ((candidate, probe) in probes) {
                val result = select<ProbeResult?> { probe.onAwait { it }; enough.onAwait { null } } ?: continue
                if (result == ProbeResult.ONLINE) { found = candidate; break }
                policy.failed(candidate, now(context))
            }
            coroutineContext.cancelChildren()
            found
        } ?: return null
        // Pairings, credentials and accounts may have changed while the probes were in flight.
        return openable(context, listOf(online))
    }
}
