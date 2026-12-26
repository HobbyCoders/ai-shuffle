package com.hobbycoders.aishuffle.ui

import com.hobbycoders.aishuffle.account.PairingInput
import com.hobbycoders.aishuffle.model.Server

/** Pure connection policy. Callers supply saved, account-scoped workers in last-used order. */
internal class WorkerFailover {
    private data class Failure(val attempts: Int, val retryAt: Long, val silent: Boolean)
    private val failures = mutableMapOf<String, Failure>()
    private var network: String? = null

    /** A process-wide caller keeps this history across ChatActivity hand-offs. [silent]: it only did not answer a probe. */
    fun failed(worker: Server, now: Long, silent: Boolean = false) {
        val origin = origin(worker) ?: return
        val previous = failures[origin]
        // Duplicate bootstrap/WebView errors must not extend the same outage forever.
        if (previous != null && now < previous.retryAt) return
        val attempts = ((previous?.attempts ?: 0) + 1).coerceAtMost(4)
        val delay = (60_000L * (1L shl (attempts - 1))).coerceAtMost(300_000L)
        failures[origin] = Failure(attempts, now + delay, silent)
    }

    /** A failure says what one network could not reach. On another one (or none, then one again) it says nothing. */
    fun onNetwork(id: String?) {
        if (id != network) { failures.clear(); network = id }
    }

    /** The owner asked for another try: every worker counts again. */
    fun forget() = failures.clear()

    /**
     * Seen down and then up again. Only answering is not enough: a worker whose chat fails
     * while it answers must stay backed off, or two of those would hand the phone back and forth.
     */
    fun recovered(worker: Server) { failures.remove(origin(worker)) }

    /** [worker] answers. That is news about one that was only silent, and none about one whose chat failed. */
    fun answers(worker: Server) { origin(worker)?.let { if (failures[it]?.silent == true) failures.remove(it) } }

    /** No credentials, insecure origins, duplicate origins, or recently failed workers. */
    fun candidates(ordered: List<Server>, now: Long, excluding: Server? = null): List<Server> {
        val excluded = excluding?.let(::origin)
        return ordered.filter { worker ->
            val origin = origin(worker)
            openable(worker) && origin != excluded &&
                now >= (failures[origin]?.retryAt ?: Long.MIN_VALUE)
        }.distinctBy { origin(it) }
    }

    /** Probe completion order never overrides the owner's last-used order. */
    fun select(ordered: List<Server>, online: Set<String>, now: Long, excluding: Server? = null): Server? =
        candidates(ordered, now, excluding).firstOrNull { it.id in online }

    /** What chat does about a worker that cannot be reached. */
    enum class Next { SEARCH_OTHERS, OFFER_CHOICE }

    companion object {
        private fun origin(worker: Server): String? = runCatching { PairingInput.origin(worker.baseUrl) }.getOrNull()

        /** Whether chat can open on [worker] at all: this phone has its key and its address is a plain HTTPS origin. */
        fun openable(worker: Server): Boolean = worker.apiKey.isNotBlank() && origin(worker) != null

        /** Tunnel/gateway failures also mean an offline worker; auth/version errors do not. */
        fun unreachableHttp(status: Int?): Boolean = status == null || status in setOf(502, 503, 504, 521, 522, 523, 524, 530)

        /**
         * The app may leave a worker it chose itself. One the owner has just picked by hand
         * stays the one they asked for: say it is unreachable and let them choose.
         */
        fun next(picked: Boolean): Next = if (picked) Next.OFFER_CHOICE else Next.SEARCH_OTHERS
    }
}
