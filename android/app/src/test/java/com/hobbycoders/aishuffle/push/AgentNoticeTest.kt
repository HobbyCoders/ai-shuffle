package com.hobbycoders.aishuffle.push

import com.hobbycoders.aishuffle.model.Server
import kotlinx.coroutines.delay
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test
import java.util.concurrent.TimeUnit

class AgentNoticeTest {
    private val json = "application/json"
    private val good = JSONObject().put("title", "Ada").put("body", "Reply to Dana Whitfield is ready to send")
        .put("focus", "post-1").put("kind", "action").toString()
    private val server = Server("saved-worker", "Worker", "https://worker.invalid", "not-a-real-key", "phone-device")
    private fun command(action: String = "alert") = AttentionCommand("dev_worker", "chat-123", 7, "episode-one",
        action, NeedsYouNotifications.FIXED_TEXT, System.currentTimeMillis() / 1000 + 600, false)
    private fun answer(changes: Map<String, Any?>): String {
        val body = JSONObject(good)
        changes.forEach { (key, value) -> if (value == null) body.remove(key) else body.put(key, value) }
        return body.toString()
    }

    @Test fun aWellFormedAnswerIsTheNotice() {
        assertEquals(AgentNotice("Ada", "Reply to Dana Whitfield is ready to send", "post-1", "action"),
            AgentNotice.parse(200, "application/json; charset=utf-8", good))
    }

    @Test fun aFinishedTasksAlertKeepsItsProgressCardAsTheFocus() {
        // A task's progress line is task-progress:<task id>, and task ids may hold . and :.
        val focus = "task-progress:build.v2:42"
        assertEquals(focus, AgentNotice.parse(200, json, answer(mapOf("focus" to focus, "kind" to "post")))?.focus)
        assertFalse(AttentionCommand.validId(focus))  // A session or worker id keeps the stricter rule.
        for (bad in listOf("a b", "a/b", "a?b", "a&b", "a#b", "\"]", "", "x".repeat(201))) {
            assertFalse(bad, AgentNotice.validFocus(bad))
        }
    }

    @Test fun anythingElseFallsBackToTheFixedText() {
        val rlo = Char(0x202E).toString()
        val bad = listOf(
            AgentNotice.parse(404, json, good), AgentNotice.parse(200, "text/html", good),
            AgentNotice.parse(200, null, good), AgentNotice.parse(200, json, "<html>login</html>"),
            AgentNotice.parse(200, json, good + " ".repeat(AgentNotice.RAW_MAX)),
            AgentNotice.parse(200, json, answer(mapOf("title" to "x".repeat(AgentNotice.TITLE_MAX + 1)))),
            AgentNotice.parse(200, json, answer(mapOf("body" to "y".repeat(AgentNotice.BODY_MAX + 1)))),
            AgentNotice.parse(200, json, answer(mapOf("body" to "line one\nline two"))),
            AgentNotice.parse(200, json, answer(mapOf("body" to "Reply" + rlo + "gnp.exe"))),
            AgentNotice.parse(200, json, answer(mapOf("body" to " "))),
            AgentNotice.parse(200, json, answer(mapOf("focus" to "../settings"))),
            AgentNotice.parse(200, json, answer(mapOf("focus" to null))),
            AgentNotice.parse(200, json, answer(mapOf("kind" to "approve"))),
            AgentNotice.parse(200, json, answer(mapOf("title" to 42))),
        )
        assertTrue(bad.all { it == null })
    }

    @Test fun theLockScreenLineIsFixedPerKindAndNeverTheText() {
        val lines = listOf("post", "brief", "action", null, "unknown").map { AgentNotice.publicText(it) }
        assertEquals(listOf("Your agent posted an update", "Your morning brief is ready",
            "Something is waiting for your OK", "A chat needs you", "A chat needs you"), lines)
    }

    @Test fun theRequestCarriesOnlyThePushIdsAndThePhonesOwnKey() {
        val request = AgentNoticeFetcher.request(server, command())
        assertEquals("https://worker.invalid/api/v1/owner/agent/notification?session_id=chat-123&version=7",
            request.url.toString())
        assertEquals("GET", request.method)
        assertEquals("Bearer not-a-real-key", request.header("Authorization"))
        assertNull(request.header("CF-Access-Client-Id"))
        val cf = AgentNoticeFetcher.request(server.copy(cfAccessClientId = "id", cfAccessClientSecret = "secret"), command())
        assertEquals("id", cf.header("CF-Access-Client-Id"))
        // Never to a plain-HTTP or path-bearing address.
        assertNull(AgentNoticeFetcher.fetch(server.copy(baseUrl = "http://worker.invalid"), command()) { error("called") })
    }

    @Test fun aSlowWorkerTimesOutToTheFixedText() {
        val started = System.nanoTime()
        val notice = AgentNoticeFetcher.fetch(server, command(), timeoutMs = 200) { delay(10_000); AgentNotice("a", "b", "c", "post") }
        assertNull(notice)
        assertTrue(TimeUnit.NANOSECONDS.toMillis(System.nanoTime() - started) < 2_000)
        assertEquals(5_000L, AgentNoticeFetcher.TIMEOUT_MS)
    }

    @Test fun aFailingCallOrAClearNeverYieldsText() {
        assertNull(AgentNoticeFetcher.fetch(server, command()) { throw java.io.IOException("unreachable") })
        var called = false
        assertNull(AgentNoticeFetcher.fetch(server, command("clear")) { called = true; null })
        assertFalse(called)
    }

    @Test fun theRealCallReadsTheWorkersAnswerAndGivesUpOnSilence() {
        val worker = MockWebServer()
        worker.start(java.net.InetAddress.getByName("127.0.0.1"), 0)
        try {
            fun local() = okhttp3.Request.Builder().url(worker.url("/api/v1/owner/agent/notification")).build()
            worker.enqueue(MockResponse().setHeader("Content-Type", json).setBody(good))
            assertEquals("post-1", AgentNoticeFetcher.fetch(server, command()) { AgentNoticeFetcher.execute(local()) }?.focus)
            worker.enqueue(MockResponse().setResponseCode(404).setHeader("Content-Type", json)
                .setBody("{\"detail\":\"No notification text\"}"))
            assertNull(AgentNoticeFetcher.fetch(server, command()) { AgentNoticeFetcher.execute(local()) })
            // The worker takes the request and never answers.
            worker.enqueue(MockResponse().setSocketPolicy(okhttp3.mockwebserver.SocketPolicy.NO_RESPONSE))
            val started = System.nanoTime()
            assertNull(AgentNoticeFetcher.fetch(server, command(), timeoutMs = 300) { AgentNoticeFetcher.execute(local()) })
            assertTrue(TimeUnit.NANOSECONDS.toMillis(System.nanoTime() - started) < 3_000)
        } finally {
            worker.shutdown()
        }
        // The worker is gone: unreachable is the fixed text too.
        assertNull(AgentNoticeFetcher.fetch(server, command()) {
            AgentNoticeFetcher.execute(okhttp3.Request.Builder().url(worker.url("/gone")).build())
        })
    }
}
