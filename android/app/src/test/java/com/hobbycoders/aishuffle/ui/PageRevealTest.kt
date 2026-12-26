package com.hobbycoders.aishuffle.ui

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/** When the loading surface lifts off a page: at once when the page says so, later for one that cannot. */
class PageRevealTest {
    private val waiting = mutableListOf<Pair<Long, () -> Unit>>()
    private var lifts = 0
    private val reveal = PageReveal({ delay, run -> waiting += delay to run }) { lifts++ }

    @Test fun aPageThatReportsReadyLiftsAtOnceAndOnce() {
        reveal.loading()
        assertTrue(reveal.pending)
        reveal.drewWorkerBar(); reveal.ready(); reveal.finished()
        assertEquals(1, lifts)
        assertFalse(reveal.pending)
        waiting.forEach { it.second() }
        assertEquals(1, lifts)
    }

    @Test fun anOlderPageLiftsAMomentAfterItsBarOrItsLoad() {
        reveal.loading(); reveal.finished(); reveal.drewWorkerBar()
        assertEquals(listOf(PageReveal.FINISHED_MS, PageReveal.BAR_MS), waiting.map { it.first })
        assertEquals(0, lifts)
        waiting[1].second()
        assertEquals(1, lifts)
    }

    @Test fun anOlderPageSeenToHaveDrawnLiftsWithoutWaitingOutTheLoad() {
        reveal.loading(); reveal.finished()
        assertTrue(reveal.mustLook)
        reveal.drew()
        assertEquals(PageReveal.DREW_MS, waiting[1].first)
        waiting[1].second()
        assertEquals(1, lifts)
        assertFalse(reveal.mustLook)
    }

    @Test fun aPageThatWillReportIsNotLiftedByItsLooks() {
        reveal.loading(); reveal.drew(); reveal.drewWorkerBar()
        reveal.willReport()
        assertFalse(reveal.mustLook)
        waiting.forEach { it.second() }
        assertEquals("a slow list must not show an empty page first", 0, lifts)
        reveal.ready()
        assertEquals(1, lifts)
        reveal.loading()
        assertTrue("the next page is looked at again", reveal.mustLook)
    }

    @Test fun aPageThatNeverSaysAnythingIsShownBeforeTheWayOutAppears() {
        reveal.loading(); reveal.willReport(); reveal.finished()
        assertTrue(waiting.single().first in 5_000 until LoadingSurface.WAY_OUT_MS)
        waiting.single().second()
        assertEquals(1, lifts)
    }

    @Test fun aReportFromThePageBeingReplacedCannotUncoverTheNext() {
        reveal.loading(); reveal.finished()
        reveal.loading()
        waiting.single().second()
        assertEquals(0, lifts)
        reveal.stopped()
        reveal.ready()
        assertEquals("a page that failed to load stays covered", 0, lifts)
    }
}
