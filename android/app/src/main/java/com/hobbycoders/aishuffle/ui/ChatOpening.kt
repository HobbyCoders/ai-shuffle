package com.hobbycoders.aishuffle.ui

/**
 * How far chat is with its worker: the one record that a resume, a network change, a deadline
 * and a late result all go by. Each stage may carry a deadline, and moving on (or leaving the
 * screen) ends the deadline of the stage before it, so nothing late acts on a newer one.
 */
internal class ChatOpening(private val later: (Long, () -> Unit) -> Unit) {
    enum class Stage {
        /** The worker is asked for a chat session. */
        ASKING,
        /** Its page is loading. [PageReveal] has the deadlines of a load. */
        LOADING,
        /** It did not answer, and another that does is looked for. */
        SEARCHING,
        /** The owner chose it and it does not answer: chat opens once this phone is on a network again. */
        WAITING,
        /** It answered, but not with chat. */
        FAILED,
        /** Its page is in view. */
        SHOWN,
    }
    enum class Next { NOTHING, ASK, SEARCH }

    var stage = Stage.ASKING
        private set
    private var step = 0

    fun to(next: Stage, deadlineMs: Long? = null, late: () -> Unit = {}) {
        stage = next
        val mine = ++step
        if (deadlineMs != null) later(deadlineMs) { if (mine == step) late() }
    }

    /** Off screen nothing runs out: [resumed] says what to start again. */
    fun hidden() { step++ }

    /** What coming back to the screen does. One [picked] by the owner is asked again, never left for another. */
    fun resumed(picked: Boolean): Next = when (stage) {
        Stage.ASKING, Stage.WAITING, Stage.FAILED -> Next.ASK
        Stage.SEARCHING -> if (picked) Next.ASK else Next.SEARCH
        Stage.LOADING, Stage.SHOWN -> Next.NOTHING
    }

    companion object {
        /** A worker that answers but gives no session for this long counts as not answering. */
        const val ASK_MS = 30_000L
    }
}
