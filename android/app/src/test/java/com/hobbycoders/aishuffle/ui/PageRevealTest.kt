package com.hobbycoders.aishuffle.ui

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/** When the loading surface lifts off a page: at once when the page says so, later for one that cannot, never off an empty one. */
class PageRevealTest {
    private val waiting = mutableListOf<Pair<Long, () -> Unit>>()
    private val looks = mutableListOf<(Boolean) -> Unit>()
    private var lifts = 0
    private var blanks = 0
    private var silences = 0
    private val reveal = PageReveal({ delay, run -> waiting += delay to run }, { looks += it }, { blanks++ }, { silences++ }) { lifts++ }
    private fun due(delay: Long) = waiting.filter { it.first == delay }.also { waiting -= it.toSet() }.forEach { it.second() }

    @Test fun aPageThatReportsReadyLiftsAtOnceAndOnce() {
        reveal.loading()
        assertTrue(reveal.pending)
        reveal.drewWorkerBar(); reveal.ready(); reveal.finished()
        assertEquals(1, lifts)
        assertFalse(reveal.pending)
        waiting.forEach { it.second() }
        assertEquals(1, lifts)
    }

    @Test fun anOlderPageLiftsAMomentAfterItsBar() {
        reveal.loading(); reveal.finished(); reveal.drewWorkerBar()
        assertEquals(0, lifts)
        due(PageReveal.BAR_MS)
        assertEquals(1, lifts)
    }

    @Test fun anOlderPageSeenToHaveDrawnLiftsWithoutWaitingOutTheLoad() {
        reveal.loading(); reveal.finished()
        assertTrue(reveal.mustLook)
        reveal.drew()
        due(PageReveal.DREW_MS)
        assertEquals(1, lifts)
        assertFalse(reveal.mustLook)
    }

    @Test fun aPageThatWillReportIsNotLiftedByItsLooks() {
        reveal.loading(); reveal.drew(); reveal.drewWorkerBar()
        reveal.willReport()
        assertFalse(reveal.mustLook)
        due(PageReveal.DREW_MS); due(PageReveal.BAR_MS)
        assertEquals("a slow list must not show an empty page first", 0, lifts)
        reveal.ready()
        assertEquals(1, lifts)
        reveal.loading()
        assertTrue("the next page is looked at again", reveal.mustLook)
    }

    @Test fun aRenderedPageThatNeverSaysAnythingIsShownBeforeTheWayOutAppears() {
        assertTrue(PageReveal.FINISHED_MS + PageReveal.ANSWER_MS < LoadingSurface.WAY_OUT_MS)
        reveal.loading(); reveal.willReport(); reveal.finished()
        due(PageReveal.FINISHED_MS)
        assertEquals("only once it is known to show something", 0, lifts)
        looks.single()(true)
        assertEquals(1, lifts)
        due(PageReveal.ANSWER_MS)
        assertEquals(1, lifts); assertEquals(0, blanks)
    }

    @Test fun aPageThatNeverDrewAnythingStaysCoveredAndSaysSoOnce() {
        reveal.loading(); reveal.finished()
        due(PageReveal.FINISHED_MS)
        looks.single()(false)
        due(PageReveal.ANSWER_MS)
        assertEquals(0, lifts); assertEquals(1, blanks); assertEquals(0, silences)
        reveal.ready()
        assertEquals("it drew after all", 1, lifts)
    }

    @Test fun aPageTooBusyToAnswerCountsAsEmpty() {
        reveal.loading(); reveal.finished()
        due(PageReveal.FINISHED_MS); due(PageReveal.ANSWER_MS)
        assertEquals(1, blanks)
        looks.single()(true)
        assertEquals("the verdict stands", 0, lifts)
    }

    @Test fun aPageThatNeverCameIsNotTheSameAsAnEmptyOne() {
        reveal.loading()
        due(PageReveal.LOAD_MS); due(PageReveal.ANSWER_MS)
        assertEquals(1, silences); assertEquals(0, blanks); assertEquals(0, lifts)
    }

    @Test fun timeOffScreenDoesNotRunOut() {
        reveal.loading(); reveal.finished()
        reveal.hidden()
        due(PageReveal.FINISHED_MS)
        assertTrue(looks.isEmpty())
        reveal.resumed()
        due(PageReveal.FINISHED_MS)
        looks.single()(false)
        assertEquals(1, blanks)
    }

    @Test fun aPageThatLoadsItselfAgainIsWatchedLikeTheFirst() {
        reveal.loading()
        assertFalse("the document that was asked for", reveal.document())
        reveal.willReport(); reveal.finished(); reveal.ready()
        assertTrue("one nobody asked for", reveal.document())
        assertTrue(reveal.pending); assertTrue(reveal.mustLook)
        reveal.finished()
        due(PageReveal.FINISHED_MS); looks.single()(false)
        assertEquals(1, blanks)
    }

    @Test fun aPageThatLoadsItselfAgainOffScreenIsWatchedOnReturn() {
        reveal.loading(); reveal.document(); reveal.finished(); reveal.ready()
        reveal.hidden()
        assertTrue(reveal.document()); reveal.finished()
        due(PageReveal.LOAD_MS); due(PageReveal.FINISHED_MS)
        assertTrue(looks.isEmpty())
        reveal.resumed()
        due(PageReveal.FINISHED_MS); looks.single()(false)
        assertEquals(1, blanks)
    }

    @Test fun aReportFromThePageBeingReplacedCannotUncoverTheNext() {
        reveal.loading(); reveal.finished()
        reveal.loading()
        due(PageReveal.FINISHED_MS)
        assertTrue(looks.isEmpty())
        assertEquals(0, lifts)
        reveal.stopped()
        reveal.ready()
        assertEquals("a page that failed to load stays covered", 0, lifts)
    }
}
