package com.hobbycoders.aishuffle.ui

import com.hobbycoders.aishuffle.ui.ChatOpening.Next
import com.hobbycoders.aishuffle.ui.ChatOpening.Stage
import org.junit.Assert.assertEquals
import org.junit.Test

/** What chat does next about its worker, whatever interrupted it. */
class ChatOpeningTest {
    private val waiting = mutableListOf<() -> Unit>()
    private val opening = ChatOpening { _, run -> waiting += run }
    private var late = 0

    @Test fun onlyTheStageItBelongsToCanRunOut() {
        opening.to(Stage.ASKING, ChatOpening.ASK_MS) { late++ }
        opening.to(Stage.LOADING)
        waiting.single()()
        assertEquals("the page is loading by now", 0, late)
        opening.to(Stage.ASKING, ChatOpening.ASK_MS) { late++ }
        waiting.last()(); waiting.first()()
        assertEquals(1, late)
    }

    @Test fun nothingRunsOutOffScreen() {
        opening.to(Stage.ASKING, ChatOpening.ASK_MS) { late++ }
        opening.hidden()
        waiting.single()()
        assertEquals(0, late)
        assertEquals("asked again on return", Next.ASK, opening.resumed(picked = false))
    }

    @Test fun comingBackAsksAWorkerThatWasWaitedForOrFailed() {
        for (picked in listOf(true, false)) {
            for (stage in listOf(Stage.ASKING, Stage.WAITING, Stage.FAILED)) { opening.to(stage); assertEquals("$stage", Next.ASK, opening.resumed(picked)) }
            for (stage in listOf(Stage.LOADING, Stage.SHOWN)) { opening.to(stage); assertEquals("$stage", Next.NOTHING, opening.resumed(picked)) }
        }
    }

    @Test fun aSearchGoesOnButNeverForAWorkerPickedByHand() {
        opening.to(Stage.SEARCHING)
        assertEquals(Next.SEARCH, opening.resumed(picked = false))
        assertEquals(Next.ASK, opening.resumed(picked = true))
    }
}
