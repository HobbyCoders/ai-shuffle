package com.hobbycoders.aishuffle.ui

import android.view.View
import android.widget.TextView
import com.hobbycoders.aishuffle.R
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import org.robolectric.shadows.ShadowLooper
import java.util.concurrent.TimeUnit

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28])
class LoadingSurfaceTest {
    class Host : NativeScreen()
    private val activity = Robolectric.buildActivity(Host::class.java).also { it.get().setTheme(R.style.Theme_AIShuffle) }.setup().get()
    private val surface = LoadingSurface(activity).also { activity.setContentView(it) }
    private fun pass(ms: Long) = ShadowLooper.shadowMainLooper().idleFor(ms, TimeUnit.MILLISECONDS)
    private fun words(): List<TextView> = mutableListOf<TextView>().also { found ->
        fun walk(view: View) {
            if (view is TextView) found += view
            if (view is android.view.ViewGroup) for (i in 0 until view.childCount) walk(view.getChildAt(i))
        }
        walk(surface)
    }
    private fun word(text: String) = words().firstOrNull { it.text.toString() == text }

    @Test fun nothingIsOpeningUntilItIsToldWhat() {
        assertFalse(surface.opening)
        assertFalse(surface.showing)
    }

    @Test fun theNameComesOnlyWhenOpeningTakesAWhileAndTheWayOutAfterThat() {
        var left = 0
        surface.opening("Studio", LoadingSurface.Action("Open another worker") { left++ })
        assertTrue(surface.opening)
        assertEquals("Opening Studio", surface.contentDescription)
        assertEquals(0f, word("Opening Studio")!!.alpha)
        pass(LoadingSurface.NAME_MS - 200)
        assertEquals(0f, word("Opening Studio")!!.alpha)
        pass(1_000)
        assertEquals(1f, word("Opening Studio")!!.alpha)
        assertEquals(View.GONE, word("Open another worker")!!.visibility)
        pass(LoadingSurface.WAY_OUT_MS)
        assertEquals(View.VISIBLE, word("Open another worker")!!.visibility)
        word("Open another worker")!!.performClick()
        assertEquals(1, left)
    }

    @Test fun liftingShowsThePageAgainToTalkBackOnce() {
        val page = View(activity)
        var shown = 0
        surface.behind = page; surface.lifted = { shown++ }
        surface.opening("Studio")
        assertEquals(View.IMPORTANT_FOR_ACCESSIBILITY_NO_HIDE_DESCENDANTS, page.importantForAccessibility)
        surface.lift(); surface.lift()
        pass(1_000)
        assertEquals(1, shown)
        assertEquals(View.GONE, surface.visibility)
        assertEquals(View.IMPORTANT_FOR_ACCESSIBILITY_AUTO, page.importantForAccessibility)
    }

    @Test fun whatWentWrongComesWithItsWaysOn() {
        surface.opening("Studio")
        var again = 0
        surface.stopped("Studio isn’t answering", "It may be switched off.", LoadingSurface.Action("Try again") { again++ },
            listOf(LoadingSurface.Action("This phone") { }))
        assertTrue(surface.showing); assertFalse(surface.opening)
        assertEquals("Studio isn’t answering", surface.findViewById<TextView>(R.id.surfaceTitle).text.toString())
        word("Try again")!!.performClick()
        assertEquals(1, again)
        assertNotNull(word("This phone"))
    }
}
