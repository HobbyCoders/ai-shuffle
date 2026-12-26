package com.hobbycoders.aishuffle.ui

import android.animation.AnimatorInflater
import android.animation.ObjectAnimator
import android.animation.StateListAnimator
import android.animation.ValueAnimator
import android.content.Context
import android.content.res.ColorStateList
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.Drawable
import android.graphics.drawable.GradientDrawable
import android.graphics.drawable.StateListDrawable
import android.os.Build
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.view.animation.PathInterpolator
import android.widget.LinearLayout
import android.widget.TextView
import androidx.core.content.ContextCompat
import androidx.core.content.res.ResourcesCompat
import com.google.android.material.button.MaterialButton
import com.hobbycoders.aishuffle.R
import com.hobbycoders.aishuffle.tools.guardConsentTouch

/**
 * The phone UI's look for native views, so a native page reads as the page it sits
 * beside: the type scale, rows and pill of frontend/src/lib/components/ui/phone-sheet.css
 * and the springs of frontend/src/lib/motion/motion.css. Large plain titles, words
 * instead of icons, hairlines instead of cards, one filled button, set in the page's own
 * typeface (res/font/inter.xml).
 */
internal object Look {
    const val QUICK_MS = 200L
    const val MOVE_MS = 380L
    val SPRING = PathInterpolator(0.22f, 1.04f, 0.3f, 1f)

    fun dp(context: Context, value: Number): Int =
        TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP, value.toFloat(), context.resources.displayMetrics).toInt()
    fun color(context: Context, id: Int) = ContextCompat.getColor(context, id)

    fun regular(context: Context): Typeface = ResourcesCompat.getFont(context, R.font.inter) ?: Typeface.SANS_SERIF
    /** Weight 600, the family's only other weight, so Android 8's plain "bold" finds it too. */
    fun semibold(context: Context): Typeface = regular(context).let {
        if (Build.VERSION.SDK_INT >= 28) Typeface.create(it, 600, false) else Typeface.create(it, Typeface.BOLD)
    }

    /** Android's "Remove animations" (and the animator scale it sets to 0). */
    fun motionAllowed(): Boolean = ValueAnimator.areAnimatorsEnabled()

    /** Text large enough that a row cannot hold a name and its value side by side. */
    fun largeText(context: Context) = context.resources.configuration.fontScale > 1.3f

    fun text(context: Context, value: CharSequence, size: Float = 17f, muted: Boolean = false) = TextView(context).apply {
        text = value; textSize = size; typeface = regular(context); letterSpacing = -0.012f
        setTextColor(color(context, if (muted) R.color.slate else R.color.ink))
        setLineSpacing(0f, 1.12f)
    }

    /** A page's name: the largest thing on it (`.tb-title` in mobile/src/shell/AppTopBar.svelte, 34/44). */
    fun pageTitle(context: Context, value: CharSequence) = lead(context, value, 34f).apply { letterSpacing = -0.032f; setLineSpacing(0f, 1.07f) }

    /** The one large thing on a sheet (`.phone-menu-lead`, 28/34). */
    fun lead(context: Context, value: CharSequence, size: Float = 28f) = text(context, value, size).apply {
        typeface = semibold(context); letterSpacing = -0.022f; setLineSpacing(0f, 1f)
        if (Build.VERSION.SDK_INT >= 28) isAccessibilityHeading = true
    }

    /** A press answers in the text itself: no box behind a row that has none. */
    fun pressable(view: View) {
        view.isClickable = true; view.isFocusable = true
        view.stateListAnimator = StateListAnimator().apply {
            addState(intArrayOf(android.R.attr.state_pressed), ObjectAnimator.ofFloat(view, View.ALPHA, 0.45f).setDuration(0))
            addState(intArrayOf(), ObjectAnimator.ofFloat(view, View.ALPHA, 1f).setDuration(QUICK_MS))
        }
        view.foreground = focusRing(view.context, 10)
        guardConsentTouch(view)
    }

    /** Keyboard and switch access: a 2dp accent ring, only while focused. */
    private fun focusRing(context: Context, radius: Int): Drawable = StateListDrawable().apply {
        addState(intArrayOf(android.R.attr.state_focused), panel(context, null, radius, R.color.accent, 2))
        addState(intArrayOf(), panel(context, null, radius))
    }

    fun panel(context: Context, fill: Int?, radius: Number, stroke: Int? = null, strokeWidth: Number = 1) = GradientDrawable().apply {
        setColor(fill?.let { color(context, it) } ?: Color.TRANSPARENT)
        cornerRadius = dp(context, radius).toFloat()
        if (stroke != null) setStroke(dp(context, strokeWidth).coerceAtLeast(1), color(context, stroke))
    }

    /** The one filled button. */
    fun pill(context: Context, label: String, danger: Boolean = false) = MaterialButton(context).apply {
        text = label; isAllCaps = false; textSize = 17f; typeface = semibold(context); letterSpacing = -0.012f
        minHeight = dp(context, 50); minimumHeight = dp(context, 50); insetTop = 0; insetBottom = 0
        cornerRadius = dp(context, 25); elevation = 0f; maxLines = 3
        setPadding(dp(context, 20), dp(context, 8), dp(context, 20), dp(context, 8))
        backgroundTintList = ColorStateList.valueOf(color(context, if (danger) R.color.danger else R.color.primary))
        setTextColor(color(context, if (danger) R.color.on_danger else R.color.on_primary))
        rippleColor = ColorStateList.valueOf(Color.TRANSPARENT)
        pressable(this)
        foreground = focusRing(context, 25)
    }

    fun hairline(context: Context) = View(context).apply { setBackgroundColor(color(context, R.color.outline)) }

    /**
     * A plain row: its name, an optional quiet second line and an optional value at the
     * end. TalkBack reads the three as one button.
     */
    fun row(context: Context, title: CharSequence, detail: CharSequence? = null, value: CharSequence? = null,
            danger: Boolean = false, muted: Boolean = false): Row {
        val row = Row(context)
        row.orientation = LinearLayout.HORIZONTAL; row.gravity = Gravity.CENTER_VERTICAL
        row.minimumHeight = dp(context, 56); row.setPadding(0, dp(context, 12), 0, dp(context, 12))
        val stacked = largeText(context)
        row.labels = LinearLayout(context).apply { orientation = LinearLayout.VERTICAL }
        row.title = text(context, title, 17f, muted).apply { if (danger) setTextColor(color(context, R.color.danger)) }
        row.labels.addView(row.title)
        row.detail = text(context, detail ?: "", 15f, muted = true).apply {
            setPadding(0, dp(context, 2), 0, 0); visibility = if (detail.isNullOrBlank()) View.GONE else View.VISIBLE
        }
        row.labels.addView(row.detail)
        row.addView(row.labels, LinearLayout.LayoutParams(0, -2, 1f))
        row.value = text(context, value ?: "", 15f, muted = true).apply { visibility = if (value.isNullOrBlank()) View.GONE else View.VISIBLE }
        if (stacked) row.labels.addView(row.value)
        else row.addView(row.value, LinearLayout.LayoutParams(-2, -2).apply { marginStart = dp(context, 16) })
        row.value.maxWidth = dp(context, if (stacked) 1000 else 180)
        pressable(row)
        if (Build.VERSION.SDK_INT >= 28) row.isScreenReaderFocusable = true
        androidx.core.view.ViewCompat.setAccessibilityDelegate(row, object : androidx.core.view.AccessibilityDelegateCompat() {
            override fun onInitializeAccessibilityNodeInfo(host: View, info: androidx.core.view.accessibility.AccessibilityNodeInfoCompat) {
                super.onInitializeAccessibilityNodeInfo(host, info)
                info.className = android.widget.Button::class.java.name
            }
        })
        return row
    }

    class Row(context: Context) : LinearLayout(context) {
        lateinit var labels: LinearLayout
        lateinit var title: TextView
        lateinit var detail: TextView
        lateinit var value: TextView
        fun setValue(text: CharSequence?) { value.text = text ?: ""; value.visibility = if (text.isNullOrBlank()) View.GONE else View.VISIBLE }
    }
}
