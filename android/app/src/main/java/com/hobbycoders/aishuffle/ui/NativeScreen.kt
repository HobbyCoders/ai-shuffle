package com.hobbycoders.aishuffle.ui

import android.content.ActivityNotFoundException
import android.content.Intent
import android.content.res.ColorStateList
import android.graphics.drawable.StateListDrawable
import android.net.Uri
import android.os.Bundle
import android.text.InputType
import android.text.TextUtils
import android.view.Gravity
import android.view.View
import android.view.WindowManager
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.ImageButton
import android.widget.LinearLayout
import android.widget.TextView
import androidx.appcompat.app.AppCompatActivity
import androidx.appcompat.widget.AppCompatEditText
import androidx.core.widget.doAfterTextChanged
import androidx.lifecycle.lifecycleScope
import com.google.android.material.button.MaterialButton
import com.hobbycoders.aishuffle.R
import com.hobbycoders.aishuffle.account.AccountDeletion
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Job
import kotlinx.coroutines.launch

/**
 * A native page in the phone UI's look (Look, Sheet): one large title, plain rows with
 * hairlines between them, one filled button. Work is single-flight and cancelled when hidden.
 */
abstract class NativeScreen : AppCompatActivity() {
    protected lateinit var content: LinearLayout
    protected lateinit var status: TextView
    private lateinit var toolbar: LinearLayout
    private var work: Job? = null
    protected var busy = false
    /** The sheet this page has open; gone with the page, never leaked across a rotation. */
    private var sheet: Sheet? = null
    protected fun dp(value: Number) = Look.dp(this, value)
    protected fun color(id: Int) = Look.color(this, id)
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        // The splash is this surface already: swap it for the page, without Android's zoom and slide.
        if (android.os.Build.VERSION.SDK_INT >= 31) splashScreen.setOnExitAnimationListener { it.remove() }
        @Suppress("DEPRECATION")
        window.setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE)
        setContentView(R.layout.activity_native_screen)
        protectSystemInsets()
        content = findViewById(R.id.screenContent)
        status = findViewById(R.id.screenStatus)
        toolbar = findViewById(R.id.screenToolbar)
        // A line of text wider than this is hard to read; keep the page a column on wide screens.
        val side = maxOf(dp(24), (resources.displayMetrics.widthPixels - dp(COLUMN_DP)) / 2)
        for (view in listOf(content, status)) view.setPadding(side, view.paddingTop, side, view.paddingBottom)
        status.accessibilityLiveRegion = View.ACCESSIBILITY_LIVE_REGION_POLITE
        status.doAfterTextChanged { status.visibility = if (it.isNullOrBlank()) View.GONE else View.VISIBLE }
        navigation()
    }
    override fun onResume() { super.onResume(); com.hobbycoders.aishuffle.tools.ToolApprovals.attach(this) }
    override fun onPause() {
        // Clear the execution host and preserve result delivery BEFORE consent can resume inline.
        com.hobbycoders.aishuffle.tools.DeviceToolsRuntime.detach(this)
        com.hobbycoders.aishuffle.tools.ToolApprovals.detach(this)
        super.onPause()
    }
    /** Back sits in the bar at the thumb, as on the phone UI's pages. Chat's fallback bar passes a [title]. */
    protected fun navigation(title: String? = null, back: Boolean = true) {
        findViewById<View>(R.id.screenBack).apply { Look.pressable(this); setOnClickListener { onBackPressedDispatcher.onBackPressed() } }
        findViewById<View>(R.id.screenThumb).visibility = if (back) View.VISIBLE else View.GONE
        toolbar.removeAllViews()
        if (title != null) toolbar.addView(Look.text(this, title).apply {
            typeface = Look.semibold(context); maxLines = 1; ellipsize = TextUtils.TruncateAt.END
            setPadding(dp(4), 0, dp(8), 0)
        }, LinearLayout.LayoutParams(0, -2, 1f))
    }
    internal fun iconButton(icon: Int, label: String, action: () -> Unit) = ImageButton(this).apply {
        setImageResource(icon); imageTintList = ColorStateList.valueOf(color(R.color.ink))
        contentDescription = label; setPadding(dp(12), dp(12), dp(12), dp(12))
        background = null
        layoutParams = LinearLayout.LayoutParams(dp(48), dp(48))
        Look.pressable(this)
        setOnClickListener { action() }
    }
    protected fun heading(title: String, description: String = "") {
        content.removeAllViews(); status.text = ""
        content.addView(Look.pageTitle(this, title).apply { setPadding(0, 0, 0, dp(8)) }, LinearLayout.LayoutParams(-1, -2))
        if (description.isNotBlank()) content.addView(Look.text(this, description, 17f, muted = true).apply { setPadding(0, 0, 0, dp(12)) },
            LinearLayout.LayoutParams(-1, -2))
        gap(8)
    }
    protected fun gap(height: Int) { content.addView(View(this), LinearLayout.LayoutParams(1, dp(height))) }
    /** Something to read, not to tap. */
    protected fun note(value: String): TextView = Look.text(this, value, 15f, muted = true).also {
        it.setPadding(0, dp(4), 0, dp(12))
        content.addView(it, LinearLayout.LayoutParams(-1, -2))
    }
    /** A quiet label over a group of rows. */
    protected fun section(label: String): TextView {
        gap(28)
        return Look.text(this, label, 15f, muted = true).also {
            it.setPadding(0, 0, 0, dp(4))
            if (android.os.Build.VERSION.SDK_INT >= 28) it.isAccessibilityHeading = true
            content.addView(it, LinearLayout.LayoutParams(-1, -2))
        }
    }
    protected fun button(label: String, danger: Boolean = false, action: () -> Unit): MaterialButton = Look.pill(this, label, danger).also {
        content.addView(it, LinearLayout.LayoutParams(-1, -2).apply { topMargin = dp(12); bottomMargin = dp(8) })
        it.setOnClickListener { if (!busy) action() }
    }
    /** A plain row. A hairline separates it from the row before it, never boxes it. */
    internal fun row(title: String, detail: String? = null, value: String? = null, danger: Boolean = false, muted: Boolean = false,
                     action: () -> Unit): Look.Row {
        if (content.childCount > 0 && content.getChildAt(content.childCount - 1) is Look.Row)
            content.addView(Look.hairline(this), LinearLayout.LayoutParams(-1, 1))
        return Look.row(this, title, detail, value, danger, muted).also {
            it.setOnClickListener { if (!busy) action() }
            content.addView(it, LinearLayout.LayoutParams(-1, -2))
        }
    }
    protected fun input(label: String, secret: Boolean = false): EditText {
        val field = AppCompatEditText(this).apply {
            hint = label; isSingleLine = true; textSize = 17f
            setTextColor(color(R.color.ink)); setHintTextColor(color(R.color.slate))
            inputType = if (secret) InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD else InputType.TYPE_CLASS_TEXT
            typeface = Look.regular(context)
            isSaveEnabled = !secret; importantForAutofill = View.IMPORTANT_FOR_AUTOFILL_NO
            minimumHeight = dp(52)
            background = StateListDrawable().apply {
                addState(intArrayOf(android.R.attr.state_focused), Look.panel(this@NativeScreen, R.color.card, 16, R.color.accent, 2))
                addState(intArrayOf(), Look.panel(this@NativeScreen, R.color.card, 16, R.color.field_outline))
            }
            setPadding(dp(16), dp(14), dp(if (secret) 72 else 16), dp(14))
        }
        val holder = FrameLayout(this)
        holder.addView(field, FrameLayout.LayoutParams(-1, -2))
        if (secret) holder.addView(Look.text(this, "Show", 15f, muted = true).apply {
            contentDescription = "Show $label"
            gravity = Gravity.CENTER; minHeight = dp(48); setPadding(dp(16), 0, dp(16), 0)
            Look.pressable(this)
            setOnClickListener {
                val hidden = field.transformationMethod != null
                field.transformationMethod = if (hidden) null else android.text.method.PasswordTransformationMethod.getInstance()
                field.setSelection(field.text?.length ?: 0)
                text = if (hidden) "Hide" else "Show"; contentDescription = "$text $label"
            }
        }, FrameLayout.LayoutParams(-2, -2, Gravity.END or Gravity.CENTER_VERTICAL))
        content.addView(holder, LinearLayout.LayoutParams(-1, -2).apply { topMargin = dp(4); bottomMargin = dp(12) })
        return field
    }
    /** Builds and opens a sheet; an earlier one closes first. */
    internal fun sheet(build: Sheet.() -> Unit): Sheet {
        sheet?.dialog?.dismiss()
        return Sheet(this).also { sheet = it; it.build(); it.show() }
    }
    protected fun confirm(title: String, message: String, label: String = "Continue", danger: Boolean = false, action: () -> Unit) {
        sheet {
            question(title); note(message)
            primary(label, danger) { dialog.dismiss(); action() }
            secondary("Cancel")
        }
    }
    protected fun openLink(url: String, noBrowser: String) {
        try { startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(url))) }
        catch (_: ActivityNotFoundException) { status.text = noBrowser }
    }
    /** Google Play requires a way to delete the account that works signed out: the public page. */
    protected fun openAccountDeletion() = openLink(AccountDeletion.PUBLIC_URL, "Install a browser to open the account deletion page.")
    protected fun runWork(message: String = "Connecting…", block: suspend () -> Unit) {
        if (work?.isActive == true) return
        work = lifecycleScope.launch {
            busy = true; status.text = message
            try { block() } catch (e: CancellationException) { throw e }
            catch (e: Exception) {
                signInExpired(e)
                status.text = e.message ?: "Could not complete this action. Check your connection and retry."
            }
            finally { busy = false }
        }
    }
    /** The account service no longer accepts this phone's sign-in: forget it here and start over. */
    protected suspend fun signInExpired(error: Exception): Boolean {
        val repo = com.hobbycoders.aishuffle.account.AccountRepository(this)
        if ((error as? com.hobbycoders.aishuffle.account.HubFailure)?.status != 401 || !repo.store.hasStoredSession()) return false
        repo.clearLocal()
        startActivity(ShellNavigation.restart(this, authExpired = true))
        finish()
        return true
    }
    override fun onStop() {
        if (work?.isActive == true) status.text = "Action paused. Try again when ready."
        work?.cancel(); busy = false
        super.onStop()
    }
    override fun onDestroy() { sheet?.dialog?.dismiss(); sheet = null; super.onDestroy() }
    private companion object { const val COLUMN_DP = 560 }
}
