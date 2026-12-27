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
    /** A search ends by then, whoever is still silent. */
    private const val SEARCH_MS = 8_000L
    /** Getting a key, start to finish. The page gives up on a switch after 30 seconds (WorkerSwitcher.svelte), and must hear first. */
    const val AUTHORIZE_MS = 25_000L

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
    /** [worker] answers now. */
    fun answers(worker: Server) = policy.answers(worker)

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

    /** What a worker that has not opened chat yet turned out to be. */
    sealed class Slow {
        /** It answers, so it is only slow. */
        object Answers : Slow()
        /** It does not, and this one does. */
        data class Instead(val server: Server) : Slow()
        /** Nobody does. */
        object NobodyAnswers : Slow()
    }

    /** [slow] has not answered chat yet. Ask it and the others at the same time. */
    suspend fun insteadOf(context: Context, slow: Server): Slow =
        slowOrGone({ WorkerPresenceProbe.check(slow) }) { search(context, slow) }
            .also { if (it != Slow.Answers) policy.failed(slow, now(context), silent = true) }

    /** Another worker that answers is worth leaving for after [ANSWER_MS]; giving up on all of them takes the whole [SEARCH_MS]. */
    internal suspend fun slowOrGone(ask: suspend () -> ProbeResult, search: suspend () -> Server?): Slow = coroutineScope {
        val own = async { withTimeoutOrNull(SEARCH_MS) { ask() } ?: ProbeResult.UNREACHABLE }
        val others = async { search() }
        try {
            val answer = withTimeoutOrNull(ANSWER_MS) { own.await() }
            if (answer != null && answer != ProbeResult.UNREACHABLE) return@coroutineScope Slow.Answers
            others.await()?.let { return@coroutineScope Slow.Instead(it) }
            if (own.await() == ProbeResult.UNREACHABLE) Slow.NobodyAnswers else Slow.Answers
        } finally { coroutineContext.cancelChildren() }
    }

    /** Gets this phone its key for a worker of the signed-in account that has not issued one yet, within [AUTHORIZE_MS]. */
    suspend fun authorize(context: Context, worker: Server): Server =
        enrolled(worker, { AccountRepository(context).sync(worker.hubServerId) }) { paired(context) }

    internal suspend fun enrolled(worker: Server, enroll: suspend () -> Unit, saved: () -> List<Server>): Server {
        var refused = false
        withTimeoutOrNull(AUTHORIZE_MS) {
            try { enroll() } catch (e: AccountWorkerSyncFailure) { refused = e.refused /* Said below, about this worker. */ }
        }
        return saved().firstOrNull { it.id == worker.id && !it.needsAccountAuthorization }
            ?: error(if (refused) "${worker.name} did not accept this phone's earlier sign-in. Try again. ${AccountWorkerSyncFailure.SIGN_IN_AGAIN}"
                else "${worker.name} did not authorize this phone. Check that it is running, then try again.")
    }

    private suspend fun search(context: Context, excluding: Server): Server? {
        val candidates = policy.candidates(paired(context).filter { ChatSessionOwner(context, it).current() }, now(context), excluding)
        val online = coroutineScope {
            val answered = CompletableDeferred<Unit>()
            val probes = candidates.map { candidate ->
                candidate to async {
                    (withTimeoutOrNull(SEARCH_MS) { WorkerPresenceProbe.check(candidate) } ?: ProbeResult.UNREACHABLE)
                        .also { if (it == ProbeResult.ONLINE) answered.complete(Unit) }
                }
            }
            val enough = async { answered.await(); delay(PREFER_MS) }
            var found: Server? = null
            for ((candidate, probe) in probes) {
                val result = select<ProbeResult?> { probe.onAwait { it }; enough.onAwait { null } } ?: continue
                if (result == ProbeResult.ONLINE) { found = candidate; break }
                policy.failed(candidate, now(context), silent = true)
            }
            coroutineContext.cancelChildren()
            found
        } ?: return null
        // Pairings, credentials and accounts may have changed while the probes were in flight.
        return openable(context, listOf(online))
    }
}
