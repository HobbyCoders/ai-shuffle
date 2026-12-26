package com.hobbycoders.aishuffle.ui

import android.content.Context
import android.view.Gravity
import android.view.View
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.TextView

/**
 * The chat screen's view tree: the fallback bar and the WebView in a column, the status
 * floating above the page's bottom bar (#1946), and the loading surface over all of it.
 * Neither takes layout space, so nothing in the page moves when one appears or goes.
 * Every view passed in must be detached; each gets exactly one parent here.
 */
internal object ChatScreenLayout {
    fun build(context: Context, toolbar: View, status: TextView, web: View, surface: View, background: Int): FrameLayout {
        val density = context.resources.displayMetrics.density
        fun dp(value: Int) = (value * density).toInt()
        val shell = LinearLayout(context).apply {
            orientation = LinearLayout.VERTICAL
            addView(toolbar, LinearLayout.LayoutParams(-1, dp(56)))
            addView(web, LinearLayout.LayoutParams(-1, 0, 1f))
        }
        val root = FrameLayout(context).apply {
            setBackgroundColor(background)
            addView(shell, FrameLayout.LayoutParams(-1, -1))
            addView(status, FrameLayout.LayoutParams(-1, -2, Gravity.BOTTOM).apply { setMargins(dp(GAP_DP), 0, dp(GAP_DP), 0) })
            addView(surface, FrameLayout.LayoutParams(-1, -1))
        }
        place(status, web, null)
        return root
    }

    /**
     * Rests the status just above what the page has at the bottom: [taken] of the page's height,
     * or the height of its usual bar when the page could not say. The page's answer is only a
     * number, and one that would push the status off the top is not believed. A translation, so
     * nothing is laid out again.
     */
    fun place(status: TextView, web: View, taken: Double?) {
        val density = status.resources.displayMetrics.density
        val room = (web.height - status.measuredHeight - 2 * GAP_DP * density).coerceAtLeast(0f)
        val bottom = taken?.takeIf { it.isFinite() && it >= 0 }?.let { (it * web.height).toFloat() }?.takeIf { it <= room } ?: (BAR_DP * density)
        status.translationY = -(bottom + GAP_DP * density)
    }

    /** The space between the status and what is around it. */
    const val GAP_DP = 10
    /** The phone UI's bar (56) and the margin under it (10): mobile/src/shell/ThumbBar.svelte. */
    private const val BAR_DP = 66
}
