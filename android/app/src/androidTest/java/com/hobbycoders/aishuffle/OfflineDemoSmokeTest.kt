package com.hobbycoders.aishuffle

import android.content.Intent
import android.content.pm.ActivityInfo
import android.view.View
import android.view.ViewGroup
import android.webkit.WebView
import androidx.test.core.app.ActivityScenario
import androidx.test.core.app.ApplicationProvider
import androidx.test.espresso.Espresso.onView
import androidx.test.espresso.action.ViewActions.scrollTo
import androidx.test.espresso.assertion.ViewAssertions.doesNotExist
import androidx.test.espresso.assertion.ViewAssertions.matches
import androidx.test.espresso.matcher.RootMatchers.withDecorView
import androidx.test.espresso.matcher.ViewMatchers.isDisplayed
import androidx.test.espresso.matcher.ViewMatchers.withContentDescription
import androidx.test.espresso.matcher.ViewMatchers.withText
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import com.hobbycoders.aishuffle.account.AccountStore
import com.hobbycoders.aishuffle.data.ServerStore
import com.hobbycoders.aishuffle.model.Server
import com.hobbycoders.aishuffle.tools.DeviceToolsRuntime
import com.hobbycoders.aishuffle.tools.ToolsPreferences
import com.hobbycoders.aishuffle.ui.OfflineDemoActivity
import com.hobbycoders.aishuffle.ui.ServerListActivity
import com.hobbycoders.aishuffle.ui.SettingsActivity
import org.hamcrest.Matchers.sameInstance
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

@RunWith(AndroidJUnit4::class)
class OfflineDemoSmokeTest {
    private val context get() = ApplicationProvider.getApplicationContext<android.content.Context>()
    private val instrumentation get() = InstrumentationRegistry.getInstrumentation()
    private fun web(view: View): WebView? {
        if (view is WebView) return view
        if (view is ViewGroup) for (i in 0 until view.childCount) web(view.getChildAt(i))?.let { return it }
        return null
    }
    private fun evaluate(scenario: ActivityScenario<OfflineDemoActivity>, code: String): String {
        val completed = CountDownLatch(1)
        var value = ""
        scenario.onActivity { activity ->
            web(activity.window.decorView)!!.evaluateJavascript(code) { value = it; completed.countDown() }
        }
        assertTrue("JavaScript callback", completed.await(5, TimeUnit.SECONDS))
        return value
    }
    private fun await(scenario: ActivityScenario<OfflineDemoActivity>, code: String) = kotlinx.coroutines.runBlocking {
        kotlinx.coroutines.withTimeout(20_000) {
            while (evaluate(scenario, code) != "true") kotlinx.coroutines.delay(100)
        }
    }
    /** Input delivery is not navigation completion: never let Espresso select the outgoing root. */
    private inline fun <reified A : android.app.Activity> screenView(
        matcher: org.hamcrest.Matcher<View>,
    ): androidx.test.espresso.ViewInteraction {
        val resumed = CountDownLatch(1)
        val result = java.util.concurrent.atomic.AtomicReference<A>()
        val monitor = androidx.test.runner.lifecycle.ActivityLifecycleMonitorRegistry.getInstance()
        val callback = androidx.test.runner.lifecycle.ActivityLifecycleCallback { activity, stage ->
            if (activity is A && stage == androidx.test.runner.lifecycle.Stage.RESUMED) {
                result.set(activity)
                resumed.countDown()
            }
        }
        // Registration and initial inspection share the main thread, so an
        // already-resumed destination or a later resume cannot be missed.
        instrumentation.runOnMainSync {
            monitor.addLifecycleCallback(callback)
            monitor.getActivitiesInStage(androidx.test.runner.lifecycle.Stage.RESUMED)
                .filterIsInstance<A>().singleOrNull()?.let { result.set(it); resumed.countDown() }
        }
        try {
            assertTrue("The single navigation action did not resume ${A::class.java.simpleName}",
                resumed.await(8, TimeUnit.SECONDS))
        } finally {
            instrumentation.runOnMainSync { monitor.removeLifecycleCallback(callback) }
        }
        val activity = requireNotNull(result.get())
        awaitNativeWindow(activity)
        android.util.Log.i("DemoNavigation", "Destination ${A::class.java.simpleName} resumed, focused and committed")
        return onView(matcher).inRoot(withDecorView(sameInstance(activity.window.decorView)))
    }
    private fun openSettings() {
        // Espresso's direct injector can beat WindowManager's input/surface
        // transaction even after focus. Reuse its acknowledged platform barrier
        // for one real tap, never a guessed quiet interval or a repeated gesture.
        tapNative(screenView<ServerListActivity>(withContentDescription("Settings")))
    }
    @Test fun realBundleComposesResetsAndBlocksNetworkAcrossRotation() {
        val servers = ServerStore.get(context).getAll()
        val account = AccountStore(context).session()
        ActivityScenario.launch<OfflineDemoActivity>(Intent(context, OfflineDemoActivity::class.java)).use { scenario ->
            await(scenario, "document.body.innerText.includes('No account')")
            scenario.onActivity {
                val settings = web(it.window.decorView)!!.settings
                assertTrue(settings.blockNetworkLoads)
                assertFalse(settings.allowFileAccess)
                assertFalse(settings.allowContentAccess)
                assertTrue(settings.domStorageEnabled)
            }
            assertEquals("true", evaluate(scenario, "typeof window.__SHUFFLE_MOBILE__ === 'undefined'"))
            evaluate(scenario, "document.querySelector('textarea').value='Local test'; document.querySelector('textarea').dispatchEvent(new Event('input',{bubbles:true})); document.querySelector('form').requestSubmit();")
            await(scenario, "document.body.innerText.includes('Preset demo reply')")
            TestScreenshots.capture("offline-demo-portrait")
            evaluate(scenario, "window.demoNetwork='pending'; fetch('https://example.com').then(()=>window.demoNetwork='escaped',()=>window.demoNetwork='blocked');")
            await(scenario, "window.demoNetwork === 'blocked'")
            evaluate(scenario, "Array.from(document.querySelectorAll('button')).find(b=>b.textContent==='Reset sample').click()")
            await(scenario, "!document.body.innerText.includes('Preset demo reply')")
            scenario.onActivity { it.requestedOrientation = ActivityInfo.SCREEN_ORIENTATION_LANDSCAPE }
            await(scenario, "document.body.innerText.includes('No account') && innerWidth > innerHeight")
            TestScreenshots.capture("offline-demo-landscape")
            scenario.recreate()
            await(scenario, "document.body.innerText.includes('No account')")
        }
        assertEquals(servers, ServerStore.get(context).getAll())
        assertEquals(account, AccountStore(context).session())
    }
}
