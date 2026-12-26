package com.hobbycoders.aishuffle.ui

import com.hobbycoders.aishuffle.model.Server
import com.hobbycoders.aishuffle.ui.WorkerSwitch.Decision
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.test.TestScope
import kotlinx.coroutines.test.advanceTimeBy
import kotlinx.coroutines.test.currentTime
import kotlinx.coroutines.test.runCurrent
import kotlinx.coroutines.test.runTest
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

/** Every worker the page asks for gets an answer, and only the latest one can open. */
@OptIn(ExperimentalCoroutinesApi::class)
class SwitchRequestsTest {
    private val laptop = Server("laptop", "Laptop", "https://laptop.example", "", "phone", accountId = "account", hubUrl = "https://hub.example", hubServerId = "laptop")
    private val studio = laptop.copy(id = "studio", name = "Studio", baseUrl = "https://studio.example")
    private val answers = mutableListOf<Pair<String?, String?>>()
    private val opened = mutableListOf<String>()
    private var asked = 0

    private fun TestScope.requests(failure: String? = null) = SwitchRequests(backgroundScope,
        authorize = { asked++; delay(10_000); if (failure != null) error(failure); it.copy(apiKey = "aim_new") },
        expired = { false }, answer = { id, refusal -> answers += id to refusal }, open = { opened += it.id })

    @Test fun aSecondTapOnTheSameWorkerIsAnsweredAndJoinsTheFirst() = runTest {
        val requests = requests()
        requests.request(Decision.NeedsAuthorization(laptop), "laptop"); runCurrent()
        requests.request(Decision.NeedsAuthorization(laptop), "laptop")
        assertEquals(listOf<Pair<String?, String?>>("laptop" to null, "laptop" to null), answers)
        testScheduler.advanceTimeBy(20_000)
        assertEquals(1, asked)
        assertEquals(listOf("laptop"), opened)
    }

    @Test fun anotherChoiceEndsTheOneBeforeIt() = runTest {
        val requests = requests()
        requests.request(Decision.NeedsAuthorization(laptop), "laptop"); runCurrent()
        requests.request(Decision.NeedsAuthorization(studio), "studio")
        testScheduler.advanceTimeBy(20_000)
        assertEquals(listOf("studio"), opened)
        assertEquals(listOf<Pair<String?, String?>>("laptop" to null, "studio" to null), answers)
    }

    @Test fun aRefusalIsTheLastWord() = runTest {
        requests(failure = "Laptop is off.").request(Decision.NeedsAuthorization(laptop), "laptop")
        testScheduler.advanceTimeBy(20_000)
        assertEquals("laptop" to "Laptop is off.", answers.last())
        assertTrue(opened.isEmpty())
    }

    /**
     * The page asks by id, an older one by address. It takes its saved drafts back when it hears the
     * refusal, and gives up by itself after 30 seconds: no answer later than that, and no switch after it.
     */
    @Test fun aKeyThatComesAfterTheDeadlineNeverSwitchesPages() {
        for (id in listOf("laptop", null)) for (heeded in listOf(true, false)) runTest {
            answers.clear(); opened.clear()
            var saved = laptop
            val refusedAt = mutableListOf<Long>()
            val requests = SwitchRequests(backgroundScope, expired = { false }, open = { opened += it.id },
                answer = { asked, refusal -> answers += asked to refusal; if (refusal != null) refusedAt += currentTime },
                authorize = { worker -> WorkerConnections.enrolled(worker, {
                    // Lookup, ticket and enrollment, each within its own limit, and all of them granted in the end.
                    val granted: suspend () -> Unit = { repeat(3) { delay(11_000) }; saved = laptop.copy(apiKey = "aim_late") }
                    // The last one may have reached the worker before it was called off: its key is there all the same.
                    if (heeded) granted() else backgroundScope.launch { granted() }.join()
                }) { listOf(saved) } })
            requests.request(Decision.NeedsAuthorization(laptop), id)
            advanceTimeBy(29_000)
            assertEquals("$id: " + answers, id to "Laptop did not authorize this phone. Check that it is running, then try again.", answers.last())
            assertEquals(1, refusedAt.size)
            assertTrue("$refusedAt", refusedAt.single() <= 28_000)
            advanceTimeBy(60_000)
            assertEquals("the key is kept for the next time", if (heeded) "" else "aim_late", saved.apiKey)
            assertTrue("opened after the refusal: $opened", opened.isEmpty())
            assertEquals("the refusal is the last word", 2, answers.size)
        }
    }

    @Test fun leavingTheScreenRefusesWhatWasUnderWayAndOpensNothing() = runTest {
        val requests = requests()
        requests.request(Decision.NeedsAuthorization(laptop), "laptop"); runCurrent()
        requests.interrupted()
        testScheduler.advanceTimeBy(20_000)
        assertEquals("laptop" to SwitchRequests.INTERRUPTED, answers.last())
        assertTrue(opened.isEmpty())
        requests.interrupted()
        assertEquals("said once", 2, answers.size)
    }

    @Test fun anOlderPageHearsOnlyRefusals() = runTest {
        val requests = requests()
        requests.request(Decision.AlreadyConnected, null)
        requests.request(Decision.NotASwitch, null)
        assertTrue(answers.isEmpty())
        requests.request(Decision.Reject(WorkerSwitch.UNKNOWN), null)
        requests.request(Decision.Open(studio), null)
        assertEquals(listOf<Pair<String?, String?>>(null to WorkerSwitch.UNKNOWN, null to null), answers)
        assertEquals(listOf("studio"), opened)
    }
}
