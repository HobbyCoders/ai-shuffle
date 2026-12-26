package com.hobbycoders.aishuffle

import android.content.Intent
import android.content.pm.ActivityInfo
import android.view.View
import android.view.ViewGroup
import android.webkit.WebView
import androidx.test.core.app.ActivityScenario
import androidx.test.core.app.ApplicationProvider
import androidx.test.espresso.action.ViewActions.scrollTo
import androidx.test.espresso.assertion.ViewAssertions.matches
import androidx.test.espresso.matcher.ViewMatchers.isDisplayed
import androidx.test.espresso.matcher.ViewMatchers.withText
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import com.hobbycoders.aishuffle.account.AccountStore
import com.hobbycoders.aishuffle.data.ServerStore
import com.hobbycoders.aishuffle.tools.DeviceToolsRuntime
import com.hobbycoders.aishuffle.tools.ToolsPreferences
import com.hobbycoders.aishuffle.ui.OfflineDemoActivity
import com.hobbycoders.aishuffle.ui.WelcomeActivity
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
    /** A cleared install: the icon opens Welcome, and the demo is one tap from there with no account or worker. */
    @Test fun launcherWithNothingSavedOpensWelcomeAndItsDemo() {
        instrumentation.runOnMainSync {
            DeviceToolsRuntime.stop(); ToolsPreferences(context).setEnabled(false); AccountStore(context).clear()
            ServerStore.get(context).apply { getAll().forEach { remove(it.id) } }
        }
        val icon = requireNotNull(context.packageManager.getLaunchIntentForPackage(context.packageName))
        assertEquals("the icon keeps the name home screens have saved", "com.hobbycoders.aishuffle.ui.ServerListActivity", icon.component?.className)
        ActivityScenario.launch<android.app.Activity>(icon).use {
            screenView<WelcomeActivity>(withText("Welcome to Shuffle")).check(matches(isDisplayed()))
            // Google Play: the way to delete the account must work signed out too.
            screenView<WelcomeActivity>(withText("Delete account")).perform(scrollTo()).check(matches(isDisplayed()))
            TestScreenshots.capture("welcome-portrait")
            tapNative(screenView<WelcomeActivity>(withText("Try the offline demo")).perform(scrollTo()))
            val demo = awaitScreen(OfflineDemoActivity::class.java)
            instrumentation.runOnMainSync { demo.finish() }
            val welcome = awaitScreen(WelcomeActivity::class.java)
            instrumentation.runOnMainSync { welcome.finish() }
        }
    }
    @Test fun realBundleComposesResetsAndBlocksNetworkAcrossRotation() {
        val servers = ServerStore.get(context).getAll()
        val account = AccountStore(context).session()?.json()?.toString()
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
        assertEquals(account, AccountStore(context).session()?.json()?.toString())
    }
}
