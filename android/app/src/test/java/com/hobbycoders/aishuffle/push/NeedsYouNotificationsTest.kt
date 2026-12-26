package com.hobbycoders.aishuffle.push

import android.app.Application
import android.app.Notification
import android.app.NotificationManager
import android.content.Context
import com.hobbycoders.aishuffle.model.Server
import com.hobbycoders.aishuffle.ui.ChatActivity
import org.junit.After
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [34])
class NeedsYouNotificationsTest {
    private val app: Application = RuntimeEnvironment.getApplication()
    private val manager = app.getSystemService(NotificationManager::class.java)
    private val server = Server("saved-worker", "Worker", "https://worker.invalid", "not-a-real-key", "phone-device")
    private fun command(version: Long, action: String = "alert", episode: String = "episode-one", silent: Boolean = false) =
        AttentionCommand("dev_worker", "chat-123", version, episode, action, "A chat needs you: Plan",
            System.currentTimeMillis() / 1000 + 600, silent)

    @After fun cleanup() {
        manager.cancelAll()
        app.getSharedPreferences("needs_you_push", Context.MODE_PRIVATE).edit().clear().commit()
    }
    @Test fun aWorkerRemovedWhileItsTextIsFetchedShowsNothing() {
        var saved: Server? = server
        NeedsYouNotifications.receive(app, mapOf("type" to "attention", "worker_id" to "dev_worker", "session_id" to "chat-123",
            "version" to "1", "episode" to "episode-one", "action" to "alert", "body" to "A chat needs you: Plan",
            "expires_at" to (System.currentTimeMillis() / 1000 + 600).toString()), { _, _ -> saved }) { _, _ -> saved = null; null }
        assertNull("the fetch ran", saved)
        assertTrue(manager.activeNotifications.isEmpty())
    }
    @Test fun highChannelGenericTextStableIdAndTapDestination() {
        NeedsYouNotifications.display(app, command(1), server)
        assertEquals(NotificationManager.IMPORTANCE_HIGH, manager.getNotificationChannel("needs-you").importance)
        val posted = manager.activeNotifications.single()
        val notification = posted.notification
        assertEquals("needs-you:chat-123", posted.tag)
        assertEquals("AI Shuffle", notification.extras.getCharSequence(Notification.EXTRA_TITLE).toString())
        assertEquals("A chat needs you: Plan", notification.extras.getCharSequence(Notification.EXTRA_TEXT).toString())
        assertTrue(notification.flags and Notification.FLAG_ONLY_ALERT_ONCE != 0)
        assertEquals(Notification.VISIBILITY_PRIVATE, notification.visibility)
        val tap = shadowOf(notification.contentIntent).savedIntent
        assertEquals("saved-worker", tap.getStringExtra(ChatActivity.EXTRA_SERVER_ID))
        assertEquals("dev_worker", tap.getStringExtra("push_worker_id"))
        assertEquals("chat-123", tap.getStringExtra("push_session_id"))
        NeedsYouNotifications.display(app, command(2, "update"), server)
        assertEquals(1, manager.activeNotifications.size)
        assertEquals(posted.id, manager.activeNotifications.single().id)
    }
    @Test fun agentTextIsPrivateTheLockScreenIsFixedAndTheTapFocusesTheCard() {
        val notice = AgentNotice("Ada", "Reply to Dana Whitfield is ready to send", "post-1", "action")
        NeedsYouNotifications.display(app, command(1), server, notice)
        val notification = manager.activeNotifications.single().notification
        assertEquals("Ada", notification.extras.getCharSequence(Notification.EXTRA_TITLE).toString())
        assertEquals(notice.body, notification.extras.getCharSequence(Notification.EXTRA_TEXT).toString())
        assertEquals(Notification.VISIBILITY_PRIVATE, notification.visibility)
        val lockScreen = notification.publicVersion
        assertEquals("AI Shuffle", lockScreen.extras.getCharSequence(Notification.EXTRA_TITLE).toString())
        assertEquals("Something is waiting for your OK", lockScreen.extras.getCharSequence(Notification.EXTRA_TEXT).toString())
        // No approve button, or any button.
        assertTrue(notification.actions.isNullOrEmpty())
        val tap = shadowOf(notification.contentIntent).savedIntent
        assertEquals("post-1", tap.getStringExtra(NeedsYouNotifications.EXTRA_FOCUS))
        assertEquals("chat-123", tap.getStringExtra("push_session_id"))
        // A later update the worker had no text for drops the old text and focus.
        NeedsYouNotifications.display(app, command(2, "update"), server, null)
        val updated = manager.activeNotifications.single().notification
        assertEquals("AI Shuffle", updated.extras.getCharSequence(Notification.EXTRA_TITLE).toString())
        assertEquals("A chat needs you: Plan", updated.extras.getCharSequence(Notification.EXTRA_TEXT).toString())
        assertNull(shadowOf(updated.contentIntent).savedIntent.getStringExtra(NeedsYouNotifications.EXTRA_FOCUS))
    }
    @Test fun anUnreachableWorkerStillShowsTheFixedTextWithAFixedLockScreen() {
        // What receive() passes on when the fetch fails or times out.
        NeedsYouNotifications.display(app, command(1), server, AgentNoticeFetcher.fetch(server, command(1)) { null })
        val notification = manager.activeNotifications.single().notification
        assertEquals("AI Shuffle", notification.extras.getCharSequence(Notification.EXTRA_TITLE).toString())
        assertEquals("A chat needs you: Plan", notification.extras.getCharSequence(Notification.EXTRA_TEXT).toString())
        assertEquals("A chat needs you", notification.publicVersion.extras.getCharSequence(Notification.EXTRA_TEXT).toString())
        assertNull(shadowOf(notification.contentIntent).savedIntent.getStringExtra(NeedsYouNotifications.EXTRA_FOCUS))
    }
    @Test fun aPushForAnUnboundWorkerFetchesNothing() {
        var fetched = false
        NeedsYouNotifications.receive(app, mapOf("type" to "attention", "worker_id" to "dev_unbound",
            "session_id" to "chat-123", "version" to "1", "episode" to "e", "action" to "alert",
            "expires_at" to (System.currentTimeMillis() / 1000 + 600).toString()),
            fetch = { _, _ -> fetched = true; null })
        assertFalse(fetched)
        assertEquals(0, manager.activeNotifications.size)
    }
    @Test fun aVersionAlreadyShownAsksTheWorkerNothingANewerOneDoes() {
        val fetched = mutableListOf<Long>()
        fun push(version: Long) = NeedsYouNotifications.receive(app, mapOf("type" to "attention", "worker_id" to "dev_worker",
            "session_id" to "chat-123", "version" to version.toString(), "episode" to "episode-one", "action" to "alert",
            "body" to "A chat needs you", "expires_at" to (System.currentTimeMillis() / 1000 + 600).toString()),
            fetch = { _, command -> fetched += command.version; AgentNotice("Ada", "New text", "post-$version", "post") },
            serverFor = { _, worker -> server.takeIf { worker == "dev_worker" } })
        push(1)
        assertEquals(listOf(1L), fetched)
        // A push-state resync of what is on screen: no request, nothing changes.
        push(1)
        assertEquals(listOf(1L), fetched)
        assertEquals("New text", manager.activeNotifications.single().notification.extras
            .getCharSequence(Notification.EXTRA_TEXT).toString())
        push(2)
        assertEquals(listOf(1L, 2L), fetched)
    }
    @Test fun persistedReceiptsBlockReplayAfterClearAndMissingSyncCancels() {
        NeedsYouNotifications.display(app, command(1), server)
        NeedsYouNotifications.display(app, command(2, "clear"), server)
        assertEquals(0, manager.activeNotifications.size)
        NeedsYouNotifications.display(app, command(1), server)
        assertEquals(0, manager.activeNotifications.size)
        NeedsYouNotifications.display(app, command(3, episode = "episode-two"), server)
        assertEquals(1, manager.activeNotifications.size)
        NeedsYouNotifications.cancelMissing(app, "dev_other", emptySet())
        assertEquals(1, manager.activeNotifications.size)
        NeedsYouNotifications.cancelMissing(app, "dev_worker", emptySet())
        assertEquals(0, manager.activeNotifications.size)
    }
    @Test fun workerBindingRecordsTheAuthenticatedPairedOrigin() {
        NeedsYouNotifications.bind(app, "dev_worker", server)
        val raw = app.getSharedPreferences("needs_you_push", Context.MODE_PRIVATE).getString("worker:dev_worker", "")!!
        val binding = org.json.JSONObject(raw)
        assertEquals(server.id, binding.getString("server"))
        assertEquals(server.deviceId, binding.getString("device"))
        assertEquals(server.baseUrl, binding.getString("origin"))
    }
    @Test fun unboundOrMalformedPushCannotDisplay() {
        NeedsYouNotifications.receive(app, mapOf("type" to "attention", "worker_id" to "../../bad"))
        assertNull(NeedsYouNotifications.server(app, "https://worker.invalid"))
        assertEquals(0, manager.activeNotifications.size)
        assertFalse(NeedsYouNotifications.authorized(app, server.copy(apiKey = "")))
    }
}
