package com.hobbycoders.aishuffle

import android.app.Activity
import android.util.Log
import android.view.View
import androidx.test.espresso.Espresso.onView
import androidx.test.espresso.ViewInteraction
import androidx.test.espresso.matcher.RootMatchers.withDecorView
import androidx.test.platform.app.InstrumentationRegistry
import androidx.test.runner.lifecycle.ActivityLifecycleCallback
import androidx.test.runner.lifecycle.ActivityLifecycleMonitorRegistry
import androidx.test.runner.lifecycle.Stage
import org.hamcrest.Matcher
import org.hamcrest.Matchers.sameInstance
import org.junit.Assert.assertTrue
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicReference

/** The screen [A] that the last single action opened, once it is resumed, focused and drawn. */
internal fun <A : Activity> awaitScreen(screen: Class<A>): A {
    val instrumentation = InstrumentationRegistry.getInstrumentation()
    val resumed = CountDownLatch(1)
    val result = AtomicReference<A>()
    val monitor = ActivityLifecycleMonitorRegistry.getInstance()
    val callback = ActivityLifecycleCallback { activity, stage ->
        if (screen.isInstance(activity) && stage == Stage.RESUMED) { result.set(screen.cast(activity)); resumed.countDown() }
    }
    // Registration and initial inspection share the main thread, so an
    // already-resumed destination or a later resume cannot be missed.
    instrumentation.runOnMainSync {
        monitor.addLifecycleCallback(callback)
        monitor.getActivitiesInStage(Stage.RESUMED).firstOrNull(screen::isInstance)?.let { result.set(screen.cast(it)); resumed.countDown() }
    }
    try {
        assertTrue("The single navigation action did not resume ${screen.simpleName}", resumed.await(8, TimeUnit.SECONDS))
    } finally {
        instrumentation.runOnMainSync { monitor.removeLifecycleCallback(callback) }
    }
    val activity = requireNotNull(result.get())
    awaitNativeWindow(activity)
    Log.i("DemoNavigation", "Destination ${screen.simpleName} resumed, focused and committed")
    return activity
}

/** Input delivery is not navigation completion: never let Espresso select the outgoing root. */
internal inline fun <reified A : Activity> screenView(matcher: Matcher<View>): ViewInteraction =
    onView(matcher).inRoot(withDecorView(sameInstance(awaitScreen(A::class.java).window.decorView)))
