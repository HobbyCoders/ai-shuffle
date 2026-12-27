package com.hobbycoders.aishuffle.ui

import com.hobbycoders.aishuffle.account.AccountWorkerSyncFailure
import com.hobbycoders.aishuffle.model.Server
import com.hobbycoders.aishuffle.presence.ProbeResult
import com.hobbycoders.aishuffle.ui.WorkerConnections.Slow
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.awaitCancellation
import kotlinx.coroutines.delay
import kotlinx.coroutines.test.currentTime
import kotlinx.coroutines.test.runTest
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

@OptIn(ExperimentalCoroutinesApi::class)
class WorkerConnectionsTest {
    private val studio = Server("studio", "Studio", "https://studio.example", "aim_studio", "phone")
    private val pending = studio.copy(id = "pending", name = "Laptop", apiKey = "", accountId = "account", hubUrl = "https://hub.example", hubServerId = "laptop")

    @Test fun aWorkerThatAnswersIsOnlySlow() = runTest {
        assertEquals(Slow.Answers, WorkerConnections.slowOrGone({ delay(500); ProbeResult.ONLINE }) { awaitCancellation() })
        assertEquals(500, currentTime)
    }

    @Test fun anotherWorkerThatAnswersIsTakenWithoutWaitingOutTheSilentOne() = runTest {
        assertEquals(Slow.Instead(studio), WorkerConnections.slowOrGone({ awaitCancellation() }) { delay(1_000); studio })
        assertTrue("$currentTime", currentTime <= 2_500)
    }

    @Test fun nobodyAnsweringEndsTheSearchInsteadOfHangingOnTheFirstWorker() = runTest {
        assertEquals(Slow.NobodyAnswers, WorkerConnections.slowOrGone({ awaitCancellation() }) { null })
        assertTrue("$currentTime", currentTime <= 8_000)
    }

    @Test fun theOnlyWorkerMayAnswerLate() = runTest {
        assertEquals(Slow.Answers, WorkerConnections.slowOrGone({ delay(5_000); ProbeResult.ONLINE }) { null })
    }

    @Test fun aKeyThatTakesTooLongIsRefusedBeforeThePageGivesUp() = runTest {
        var saved = pending
        val outcome = runCatching {
            // Registry, ticket and enrollment, each within its own time limit.
            WorkerConnections.enrolled(pending, { repeat(3) { delay(12_000) }; saved = pending.copy(apiKey = "aim_late") }) { listOf(saved) }
        }
        assertEquals("Laptop did not authorize this phone. Check that it is running, then try again.", outcome.exceptionOrNull()?.message)
        assertTrue("before the page's 30 seconds: $currentTime", currentTime <= 28_000)
        testScheduler.advanceUntilIdle()
        assertEquals("the late request is over", pending, saved)
    }

    @Test fun aRefusedSignInSaysToSignInAgain() = runTest {
        val outcome = runCatching {
            WorkerConnections.enrolled(pending, { throw AccountWorkerSyncFailure(1, retryable = false, refused = true) }) { listOf(pending) }
        }
        assertTrue(outcome.exceptionOrNull()!!.message!!.contains("sign out of your account in this app and sign in again"))
    }

    @Test fun aKeyInTimeOpensTheWorker() = runTest {
        var saved = pending
        assertEquals("aim_new", WorkerConnections.enrolled(pending, { delay(9_000); saved = pending.copy(apiKey = "aim_new") }) { listOf(saved) }.apiKey)
    }
}
