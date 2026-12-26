package com.hobbycoders.aishuffle.ui

import android.app.Activity
import android.content.ComponentName
import android.content.pm.ActivityInfo
import android.graphics.Color
import android.view.View
import android.view.ViewGroup
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.TextView
import com.hobbycoders.aishuffle.R
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertSame
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment

/** The chat view tree must build on create (a double-parented view crashed chat) and status must take no layout space (#1946). */
@RunWith(RobolectricTestRunner::class)
class ChatScreenLayoutTest {

    private class Screen(val root: FrameLayout, val toolbar: View, val status: TextView, val web: View, val surface: View)

    /** As ChatActivity does: start from NativeScreen's layout, detach its toolbar and status, build the chat tree. */
    private fun chat(activity: Activity): Screen {
        activity.setContentView(R.layout.activity_native_screen)
        val toolbar = activity.findViewById<LinearLayout>(R.id.screenToolbar)
        val status = activity.findViewById<TextView>(R.id.screenStatus)
        (toolbar.parent as ViewGroup).removeView(toolbar)
        (status.parent as ViewGroup).removeView(status)
        // Robolectric's WebView stub does not measure like the real one; the chat viewport
        // is any view to this layout.
        val web = View(activity)
        val surface = View(activity)
        val root = ChatScreenLayout.build(activity, toolbar, status, web, surface, Color.WHITE)
        activity.setContentView(root)
        return Screen(root, toolbar, status, web, surface)
    }
    private fun layout(root: View) {
        root.measure(View.MeasureSpec.makeMeasureSpec(1080, View.MeasureSpec.EXACTLY), View.MeasureSpec.makeMeasureSpec(2000, View.MeasureSpec.EXACTLY))
        root.layout(0, 0, 1080, 2000)
    }

    @Test fun buildsTheChatTreeWithStatusOnlyAsAnOverlay() {
        Robolectric.buildActivity(Activity::class.java).setup().use { controller ->
            val screen = chat(controller.get())
            assertSame(screen.root, screen.status.parent)
            val shell = screen.web.parent as LinearLayout
            assertSame(screen.root, shell.parent)
            assertSame(shell, screen.toolbar.parent)
            for (index in 0 until shell.childCount) assertNotEquals(screen.status, shell.getChildAt(index))
            // Over the page and anything said about it, until the page has drawn.
            assertSame(screen.surface, screen.root.getChildAt(screen.root.childCount - 1))
        }
    }

    @Test fun statusFloatsAboveThePagesBottomBarWithoutMovingTheChat() {
        Robolectric.buildActivity(Activity::class.java).setup().use { controller ->
            val screen = chat(controller.get())
            // As for an older worker page, which leaves the bar to the app.
            screen.toolbar.visibility = View.VISIBLE
            screen.status.visibility = View.GONE
            layout(screen.root)
            val top = screen.web.top
            val height = screen.web.height
            assertTrue("web top " + top, top > 0)
            assertTrue("web height " + height, height > 0)

            screen.status.text = WorkerAssetLoader.RESTARTING_MESSAGE
            screen.status.visibility = View.VISIBLE
            layout(screen.root)
            assertEquals(top, screen.web.top)
            assertEquals(height, screen.web.height)
            assertTrue(screen.status.height > 0)
            val density = screen.root.resources.displayMetrics.density
            fun bottom() = screen.status.bottom + screen.status.translationY
            // Until the page answers: clear of its usual bar, 56 dp with 10 under it.
            assertTrue("${bottom()}", bottom() <= screen.root.height - 66 * density)
            // Above a composer that takes a third of the page, or one with a headline over it.
            for (taken in listOf(0.33, 0.6)) {
                ChatScreenLayout.place(screen.status, screen.web, taken)
                assertEquals(screen.web.bottom - taken * height - 10 * density, bottom().toDouble(), 2.0)
                assertEquals(height, screen.web.height)
            }
            // An answer that would push it off the top, or is no number, is not believed.
            for (taken in listOf(1.0, 7.0, -3.0, Double.NaN, Double.POSITIVE_INFINITY)) {
                ChatScreenLayout.place(screen.status, screen.web, taken)
                assertTrue("$taken", screen.status.top + screen.status.translationY >= screen.web.top)
                assertTrue("$taken", bottom() <= screen.root.height - 66 * density)
            }
        }
    }
}
