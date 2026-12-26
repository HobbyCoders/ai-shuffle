package com.hobbycoders.aishuffle.ui

import android.os.Build
import android.os.Handler
import android.os.Looper
import android.view.accessibility.AccessibilityManager
import android.widget.TextView

/**
 * A chat status message that goes away by itself (#1946): after [duration], or when the
 * owner taps it. One for a file (image, media, linked file) that failed to load through
 * WorkerAssetLoader also clears when a later file loads, so one failure during a worker
 * restart does not leave a notice up. A [sticky] one says what is still going on, such as
 * a file being saved, and stays until the next message.
 *
 * Clearing removes only this notice: a newer status (a page failure, a download) that
 * has replaced it on the shared status view stays on screen.
 */
internal class StatusNotice(
    private val status: TextView,
    private val handler: Handler = Handler(Looper.getMainLooper()),
) {
    /** The notice this owns, or null once cleared. */
    var message: String? = null
        private set
    private val expire = Runnable { clear() }

    fun show(text: String, sticky: Boolean = false) {
        handler.removeCallbacks(expire)
        message = text
        status.text = text
        if (!sticky) handler.postDelayed(expire, duration(text))
    }

    fun clear() {
        handler.removeCallbacks(expire)
        val shown = message ?: return
        message = null
        if (status.text.toString() == shown) status.text = ""
    }

    /** Longer for a long sentence, and for someone who asked Android for more time to read. */
    internal fun duration(text: String): Long {
        val wanted = maxOf(DURATION_MS, text.length * READ_MS)
        if (Build.VERSION.SDK_INT < 29) return wanted
        val manager = status.context.getSystemService(AccessibilityManager::class.java) ?: return wanted
        return manager.getRecommendedTimeoutMillis(wanted.toInt(), AccessibilityManager.FLAG_CONTENT_TEXT).toLong()
    }

    companion object {
        const val DURATION_MS = 5_000L
        private const val READ_MS = 60L
    }
}
