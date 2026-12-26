package com.hobbycoders.aishuffle.ui

import android.content.Intent
import androidx.appcompat.app.AppCompatActivity
import com.hobbycoders.aishuffle.R
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config

/**
 * The page's own controls are how the phone reaches the native pages while connected
 * (#951). This drives the messages the page posts through the same parse and routing
 * chat uses.
 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [34])
class ShellNavigationTest {
    private fun chat() = Robolectric.buildActivity(AppCompatActivity::class.java).also {
        it.get().setTheme(R.style.Theme_AIShuffle)
    }.setup()

    /** Opened on top of chat, so Back returns to it. */
    private fun assertAboveChat(started: Intent) {
        assertNotEquals(0, started.flags and Intent.FLAG_ACTIVITY_SINGLE_TOP)
        assertEquals(0, started.flags and (Intent.FLAG_ACTIVITY_CLEAR_TOP or Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TASK))
    }

    @Test fun eachMessageOpensItsNativePageAboveChat() {
        chat().use { controller ->
            val activity = controller.get()
            for ((raw, section) in listOf("{\"type\":\"app-settings\"}" to "", "{\"type\":\"app-settings\",\"section\":\"tools\"}" to "tools",
                    "{\"type\":\"app-settings\",\"section\":\"account\"}" to "account", "{\"type\":\"app-settings\",\"section\":\"sign-out\"}" to "",
                    "{\"type\":\"workers\"}" to "workers")) {
                activity.startActivity(requireNotNull(ShellNavigation.intent(activity, MobileUi.shellMessage(raw))) { "$raw must open a page" })
                val started = shadowOf(activity).nextStartedActivity
                assertEquals(raw, ThisPhoneActivity::class.java.name, started.component?.className)
                assertEquals(raw, section, started.getStringExtra(ThisPhoneActivity.EXTRA_SECTION))
                assertAboveChat(started)
            }
            activity.startActivity(ShellNavigation.intent(activity, MobileUi.shellMessage("{\"type\":\"add-worker\"}")))
            val add = shadowOf(activity).nextStartedActivity
            assertEquals(AddServerActivity::class.java.name, add.component?.className)
            assertAboveChat(add)
            assertNull(shadowOf(activity).nextStartedActivity)
        }
    }

    @Test fun chatRoutesAppSettingsToThisPhone() {
        // No onCreate: this exercises ChatActivity's message branch without connecting to a worker.
        val activity = Robolectric.buildActivity(ChatActivity::class.java).get()
        activity.handleShellMessage(MobileUi.shellMessage("{\"type\":\"app-settings\",\"section\":\"workers\"}"))
        val started = shadowOf(activity).nextStartedActivity
        assertEquals(ThisPhoneActivity::class.java.name, started.component?.className)
        assertAboveChat(started)
        assertNull(shadowOf(activity).nextStartedActivity)
    }

    @Test fun chatReplacesEverythingAndSaysWhoChoseTheWorker() {
        chat().use { controller ->
            val server = com.hobbycoders.aishuffle.model.Server("studio", "Studio", "https://studio.example", "aim_x", "phone")
            for (picked in listOf(true, false)) {
                val intent = ShellNavigation.chat(controller.get(), server, picked)
                assertEquals(ChatActivity::class.java.name, intent.component?.className)
                assertEquals("studio", intent.getStringExtra(ChatActivity.EXTRA_SERVER_ID))
                assertEquals(picked, intent.getBooleanExtra(ChatActivity.EXTRA_PICKED, !picked))
                assertNotEquals(0, intent.flags and Intent.FLAG_ACTIVITY_CLEAR_TASK)
                // Only the id travels: the credential stays in the encrypted store.
                assertEquals(setOf(ChatActivity.EXTRA_SERVER_ID, ChatActivity.EXTRA_PICKED), intent.extras!!.keySet())
            }
        }
    }

    @Test fun aSwitchStaysInTheTaskAndClosesTheOldChat() {
        chat().use { controller ->
            val activity = controller.get()
            val server = com.hobbycoders.aishuffle.model.Server("studio", "Studio", "https://studio.example", "aim_x", "phone")
            ShellNavigation.switchChat(activity, server, picked = true)
            val started = shadowOf(activity).nextStartedActivity
            assertEquals(ChatActivity::class.java.name, started.component?.className)
            assertEquals("a new task would show an empty window first", 0, started.flags and Intent.FLAG_ACTIVITY_NEW_TASK)
            assertTrue(activity.isFinishing)
        }
    }

    @Test fun otherMessagesOpenNothing() {
        chat().use { controller ->
            val activity = controller.get()
            for (raw in listOf("{\"type\":\"worker-bar\",\"shown\":true}", "{\"type\":\"voice-call\",\"active\":true}",
                    "{\"type\":\"settings\"}", "{\"type\":\"ui-ready\"}", "{\"type\":\"worker-list\"}", "{\"type\":\"connect\",\"worker\":\"x\"}",
                    "{\"type\":\"app-settings\",\"pad\":\"" + "x".repeat(300) + "\"}", null)) {
                assertNull(raw.toString(), ShellNavigation.intent(activity, MobileUi.shellMessage(raw)))
            }
        }
    }
}
