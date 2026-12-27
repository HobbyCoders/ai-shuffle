package com.hobbycoders.aishuffle.ui

import android.content.Context
import android.content.SharedPreferences
import android.view.View
import android.view.ViewGroup
import android.widget.TextView
import com.hobbycoders.aishuffle.BuildConfig
import com.hobbycoders.aishuffle.R
import com.hobbycoders.aishuffle.data.ServerStore
import com.hobbycoders.aishuffle.model.Server
import com.hobbycoders.aishuffle.tools.DeviceToolsRuntime
import com.hobbycoders.aishuffle.tools.ToolsAuthorizationRevoked
import com.hobbycoders.aishuffle.tools.ToolsPreferences
import kotlinx.coroutines.runBlocking
import org.junit.After
import org.junit.Assert.*
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.annotation.Config
import org.robolectric.shadows.ShadowDialog
import org.robolectric.shadows.ShadowLooper

/**
 * Each control is one short line; what consent depends on must still be read before the button that grants it.
 * The release builds and tests the Google Play version, which has no app control, so both versions must pass.
 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28])
class ToolSettingsTest {
    private val context get() = RuntimeEnvironment.getApplication()
    private val server = Server.create("Studio", "https://studio.example", "test-only")

    private val instance = ServerStore::class.java.getDeclaredField("instance").apply { isAccessible = true }

    /** The real store, without the key store that Robolectric does not have. */
    @Before fun store() {
        val preferences = context.getSharedPreferences("tool-settings", Context.MODE_PRIVATE).apply { edit().clear().commit() }
        instance.set(null, ServerStore::class.java.getDeclaredConstructor(SharedPreferences::class.java).apply { isAccessible = true }.newInstance(preferences))
    }
    @After fun stop() {
        DeviceToolsRuntime.stop(); ToolsPreferences(context).setEnabled(false); instance.set(null, null)
    }

    private fun texts(view: View): List<TextView> = listOfNotNull(view as? TextView) +
        if (view is ViewGroup) (0 until view.childCount).flatMap { texts(view.getChildAt(it)) } else emptyList()
    private fun tap(root: View, label: String) {
        var view: View? = texts(root).single { it.text.toString() == label }
        while (view != null && !view.isClickable) view = view.parent as? View
        requireNotNull(view) { "Nothing to tap at $label" }.performClick()
        ShadowLooper.idleMainLooper()
    }
    private fun open(run: (View) -> Unit) = Robolectric.buildActivity(ToolSettingsActivity::class.java)
        .also { it.get().setTheme(R.style.Theme_AIShuffle) }.setup().use { run(it.get().window.decorView) }

    /** Every fact, in the sheet that asks, above the button that agrees; nothing is granted before the tap. */
    private fun assertAsks(facts: List<String>, agree: String) {
        val dialog = requireNotNull(ShadowDialog.getLatestDialog())
        assertTrue(dialog.isShowing)
        val shown = texts(dialog.window!!.decorView).map { it.text.toString() }
        val button = shown.indexOf(agree)
        assertTrue("$agree is missing: $shown", button >= 0)
        for (fact in facts) assertTrue("Not said before $agree: $fact", shown.indexOf(fact) in 0 until button)
    }

    @Test fun standardToolsSayEverythingBeforeAllow() {
        ServerStore.get(context).apply { add(server); selectedToolsServerId = server.id }
        open { root ->
            tap(root, "Turn on standard tools")
            assertAsks(listOf("Studio can request phone actions while Shuffle is visible. You can turn this off at any time.") + ToolSettingsActivity.STANDARD_FACTS, "Allow")
            assertFalse(ToolsPreferences(context).enabled)
            tap(ShadowDialog.getLatestDialog().window!!.decorView, "Allow")
            assertTrue(ToolsPreferences(context).enabled)
        }
    }

    @Test fun onlyChoosingAWorkerAsksIt() {
        val laptop = Server.create("Laptop", "https://laptop.example", "test-only")
        ServerStore.get(context).apply { add(server); add(laptop); selectedToolsServerId = server.id }
        // The secure journal is missing here, so no call uses the choice up.
        val picked = DeviceToolsRuntime::class.java.getDeclaredField("picked").apply { isAccessible = true }
        open { root ->
            assertFalse("Opening the screen asks nothing", picked.getBoolean(null))
            tap(root, "Worker")
            tap(ShadowDialog.getLatestDialog().window!!.decorView, "Laptop")
            assertEquals(laptop.id, ServerStore.get(context).selectedToolsServerId)
            assertTrue(picked.getBoolean(null))
            runBlocking { DeviceToolsRuntime.announce(laptop) { throw ToolsAuthorizationRevoked("Waiting for approval. Code: K7M-4PX.") } }
            ShadowLooper.idleMainLooper()
            val shown = "Waiting for approval. Code: K7M-4PX. ${ToolSettingsActivity.PICK_AGAIN}"
            assertTrue(texts(root).any { it.text.toString() == shown })
        }
        val fromWorker = android.content.Intent(context, ToolSettingsActivity::class.java).putExtra("server_id", server.id)
        Robolectric.buildActivity(ToolSettingsActivity::class.java, fromWorker).also { it.get().setTheme(R.style.Theme_AIShuffle) }.setup().use {
            assertEquals(server.id, ServerStore.get(context).selectedToolsServerId)
            assertTrue("Phone tools under a worker is a choice too", picked.getBoolean(null))
        }
    }

    @Test fun accessibilitySettingsSayWhatTheServiceMayDoFirst() = open { root ->
        if (!BuildConfig.APP_CONTROL) {
            val shown = texts(root).map { it.text.toString() }
            assertFalse("Open Android Accessibility settings" in shown)
            assertTrue("App control isn't part of the Google Play version. The APK from hobbycoders.com includes it." in shown)
            return@open
        }
        tap(root, "Open Android Accessibility settings")
        assertAsks(listOf(ToolSettingsActivity.ACCESSIBILITY, ToolSettingsActivity.APP_CONTROL, ToolSettingsActivity.BLOCKED), "Open settings")
    }

    @Test fun everyFactCanBeReadAgainAtAnyTime() = open { root ->
        tap(root, "What tools can do")
        assertAsks(ToolSettingsActivity.STANDARD_FACTS, "Done")
        if (BuildConfig.APP_CONTROL) assertAsks(ToolSettingsActivity.APP_FACTS, "Done")
        else {
            val shown = texts(ShadowDialog.getLatestDialog().window!!.decorView).map { it.text.toString() }
            assertTrue("The Play version names app control: $shown", ToolSettingsActivity.APP_FACTS.none { it in shown })
        }
    }
}
