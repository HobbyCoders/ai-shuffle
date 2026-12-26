package com.hobbycoders.aishuffle.ui

import android.animation.ValueAnimator
import android.content.Context
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.LinearGradient
import android.graphics.Paint
import android.graphics.Path
import android.graphics.Shader
import android.os.SystemClock
import android.view.View
import com.hobbycoders.aishuffle.R
import kotlin.math.PI
import kotlin.math.sin

/**
 * The phone UI's "working" line (frontend/src/lib/components/ui/StateLine.svelte), drawn
 * natively: three strands weaving through each other, fading at both ends. [settle] lets
 * it fall flat when the work is done. It draws only while it is on screen, and holds
 * still when animations are turned off.
 */
internal class WeaveLine(context: Context) : View(context) {
    /** Period and height in dp, stroke, strength, and seconds per period (negative runs back). */
    private class Strand(val period: Float, val rise: Float, val stroke: Float, val alpha: Float, val seconds: Float)

    private val density = resources.displayMetrics.density
    private val strands = listOf(
        Strand(18f, 4.7f, 1.7f, 1f, 1.5f),
        Strand(23f, -4f, 1.6f, 0.55f, -2.3f),
        Strand(15f, 3f, 1.5f, 0.32f, 1.05f),
    )
    private val paints = strands.map { Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.STROKE; strokeWidth = it.stroke * density } }
    private val path = Path()
    private var height01 = 1f
    private var settling: ValueAnimator? = null

    init {
        id = R.id.weaveLine
        importantForAccessibility = IMPORTANT_FOR_ACCESSIBILITY_NO
    }

    fun weave() { settling?.cancel(); height01 = 1f; invalidate() }

    fun settle() {
        settling?.cancel()
        if (!Look.motionAllowed()) return
        settling = ValueAnimator.ofFloat(height01, 0f).apply {
            duration = Look.MOVE_MS; interpolator = Look.SPRING
            addUpdateListener { height01 = (it.animatedValue as Float).coerceAtLeast(0f); invalidate() }
            start()
        }
    }

    override fun onSizeChanged(width: Int, height: Int, oldWidth: Int, oldHeight: Int) {
        val accent = Look.color(context, R.color.accent)
        paints.forEachIndexed { index, paint ->
            val full = Color.argb((255 * strands[index].alpha).toInt(), Color.red(accent), Color.green(accent), Color.blue(accent))
            val none = full and 0x00FFFFFF
            // One half, mirrored. With all four stops in one gradient, Android 14 looks them up in an array,
            // and that read crashes the software GPU of its emulator.
            paint.shader = LinearGradient(0f, 0f, width / 2f, 0f, intArrayOf(none, full, full),
                floatArrayOf(0f, 0.44f, 1f), Shader.TileMode.MIRROR)
        }
    }

    override fun onDraw(canvas: Canvas) {
        val seconds = if (Look.motionAllowed()) (SystemClock.uptimeMillis() % 600_000L) / 1000f else 0f
        val middle = height / 2f
        val step = density
        strands.forEachIndexed { index, strand ->
            val phase = seconds / strand.seconds
            path.rewind()
            var x = 0f
            while (x <= width) {
                val y = middle - strand.rise * density * height01 * sin(2 * PI * (x / (strand.period * density) + phase)).toFloat()
                if (x == 0f) path.moveTo(x, y) else path.lineTo(x, y)
                x += step
            }
            canvas.drawPath(path, paints[index])
        }
        // It moves some 12 dp a second, and shares the main thread with a page that is starting up.
        if (Look.motionAllowed() && height01 > 0f && isShown) postInvalidateDelayed(FRAME_MS)
    }

    private companion object { const val FRAME_MS = 33L }

    override fun onVisibilityAggregated(isVisible: Boolean) {
        super.onVisibilityAggregated(isVisible)
        if (isVisible) invalidate()
    }

    override fun onDetachedFromWindow() { settling?.cancel(); super.onDetachedFromWindow() }
}
