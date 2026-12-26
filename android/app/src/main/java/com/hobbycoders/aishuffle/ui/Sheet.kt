package com.hobbycoders.aishuffle.ui

import android.content.Context
import android.text.TextUtils
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.widget.CheckedTextView
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.TextView
import androidx.core.view.AccessibilityDelegateCompat
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.accessibility.AccessibilityNodeInfoCompat
import androidx.core.widget.NestedScrollView
import com.google.android.material.bottomsheet.BottomSheetBehavior
import com.google.android.material.bottomsheet.BottomSheetDialog
import com.hobbycoders.aishuffle.R

/**
 * The app's one bottom sheet, native twin of the phone UI's
 * (frontend/src/lib/components/ui/PhoneSheet.svelte): a rounded panel floating a thumb's
 * width off the edges, a grab handle, one title, plain rows and at most one filled button.
 * It replaces system alert dialogs; dragging it down, Back and a tap beside it close it.
 *
 * The filled button is [android.R.id.button1] and the way out [android.R.id.button2], as in
 * the dialogs this replaced.
 */
internal class Sheet(private val context: Context) {
    val dialog = BottomSheetDialog(context, R.style.Theme_AIShuffle_Sheet)
    private val body = LinearLayout(context).apply {
        orientation = LinearLayout.VERTICAL
        setPadding(dp(24), dp(4), dp(24), dp(16))
    }
    private fun dp(value: Number) = Look.dp(context, value)

    /** The quiet header line: what the sheet is about. */
    fun title(value: String) = apply {
        body.addView(Look.text(context, value, 16f).apply {
            typeface = Look.semibold(context); gravity = Gravity.CENTER_VERTICAL; minHeight = dp(48)
            maxLines = 2; ellipsize = TextUtils.TruncateAt.END
            if (android.os.Build.VERSION.SDK_INT >= 28) isAccessibilityHeading = true
        }, LinearLayout.LayoutParams(-1, -2))
    }

    /** The one large thing, for a sheet that asks a question. */
    fun question(value: String) = apply {
        body.addView(Look.lead(context, value, 24f).apply { setPadding(0, dp(16), 0, dp(8)) }, LinearLayout.LayoutParams(-1, -2))
    }

    fun note(value: String): TextView = Look.text(context, value, 15f, muted = true).also {
        it.setPadding(0, dp(4), 0, dp(12))
        body.addView(it, LinearLayout.LayoutParams(-1, -2))
    }

    fun row(label: String, detail: String? = null, value: String? = null, danger: Boolean = false, action: () -> Unit): Look.Row {
        val row = Look.row(context, label, detail, value, danger)
        row.setOnClickListener { dialog.dismiss(); action() }
        body.addView(row, LinearLayout.LayoutParams(-1, -2))
        return row
    }

    /** One choice in a list. [single] reads as a radio button and closes the sheet; otherwise the tick stays open to change. */
    fun choice(label: String, detail: String? = null, checked: Boolean, single: Boolean, action: (Boolean) -> Unit): Look.Row {
        val row = Look.row(context, label, detail)
        val tick = CheckedTextView(context).apply { importantForAccessibility = View.IMPORTANT_FOR_ACCESSIBILITY_NO; isChecked = checked }
        fun show() {
            row.setValue(if (tick.isChecked) "✓" else null)
            row.value.importantForAccessibility = View.IMPORTANT_FOR_ACCESSIBILITY_NO
            row.title.typeface = if (tick.isChecked) Look.semibold(context) else Look.regular(context)
        }
        show()
        ViewCompat.setAccessibilityDelegate(row, object : AccessibilityDelegateCompat() {
            override fun onInitializeAccessibilityNodeInfo(host: View, info: AccessibilityNodeInfoCompat) {
                super.onInitializeAccessibilityNodeInfo(host, info)
                info.className = if (single) "android.widget.RadioButton" else "android.widget.CheckBox"
                info.isCheckable = true; info.isChecked = tick.isChecked
            }
        })
        row.setOnClickListener {
            if (single) { dialog.dismiss(); action(true) } else { tick.toggle(); show(); action(tick.isChecked) }
        }
        body.addView(row, LinearLayout.LayoutParams(-1, -2))
        return row
    }

    fun primary(label: String, danger: Boolean = false, action: () -> Unit): View = Look.pill(context, label, danger).also {
        it.id = android.R.id.button1
        it.setOnClickListener { action() }
        body.addView(it, LinearLayout.LayoutParams(-1, -2).apply { topMargin = dp(8) })
    }

    fun secondary(label: String, action: () -> Unit = { dialog.dismiss() }): View = Look.text(context, label).also {
        it.id = android.R.id.button2
        it.gravity = Gravity.CENTER; it.minHeight = dp(52); it.setPadding(dp(8), dp(8), dp(8), dp(8))
        Look.pressable(it)
        it.setOnClickListener { action() }
        body.addView(it, LinearLayout.LayoutParams(-1, -2).apply { topMargin = dp(4) })
    }

    /** Lays the panel out and opens it fully; there is no half-open state to understand. */
    fun show(): BottomSheetDialog {
        val panel = LinearLayout(context).apply {
            orientation = LinearLayout.VERTICAL
            background = Look.panel(context, R.color.popover, 28, R.color.outline)
            clipToOutline = true
            // A tap on the panel is not a tap beside it.
            isClickable = true
            importantForAccessibility = View.IMPORTANT_FOR_ACCESSIBILITY_NO
            addView(View(context).apply { background = Look.panel(context, R.color.outline_strong, 2) },
                LinearLayout.LayoutParams(dp(32), dp(4)).apply { gravity = Gravity.CENTER_HORIZONTAL; topMargin = dp(8) })
            addView(NestedScrollView(context).apply { isVerticalScrollBarEnabled = false; addView(body) }, LinearLayout.LayoutParams(-1, -2))
        }
        val margins = FrameLayout(context).apply {
            setPadding(dp(8), dp(8), dp(8), dp(8))
            addView(panel, FrameLayout.LayoutParams(-1, -2))
        }
        dialog.setContentView(margins, ViewGroup.LayoutParams(-1, -2))
        ViewCompat.setOnApplyWindowInsetsListener(margins) { view, insets ->
            val safe = insets.getInsets(WindowInsetsCompat.Type.navigationBars() or WindowInsetsCompat.Type.displayCutout())
            view.setPadding(dp(8) + safe.left, dp(8), dp(8) + safe.right, dp(8) + safe.bottom)
            insets
        }
        dialog.behavior.skipCollapsed = true
        dialog.behavior.state = BottomSheetBehavior.STATE_EXPANDED
        dialog.show()
        return dialog
    }
}
