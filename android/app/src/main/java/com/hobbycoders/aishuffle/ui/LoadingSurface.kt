package com.hobbycoders.aishuffle.ui

import android.content.Context
import android.view.Gravity
import android.view.View
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import com.hobbycoders.aishuffle.R

/**
 * The one screen between an icon tap and the page: the app's surface with the working line
 * in the middle. It continues the splash, carries across a worker switch, and fades off the
 * page once that has drawn. The worker's name comes in only if opening takes a while, and a
 * way out after that. When chat cannot open it says why, in place, with what to do.
 */
internal class LoadingSurface(context: Context) : FrameLayout(context) {
    class Action(val label: String, val run: () -> Unit)

    private fun dp(value: Number) = Look.dp(context, value)
    private val line = WeaveLine(context)
    private val name = Look.text(context, "", 17f, muted = true).apply { gravity = Gravity.CENTER; alpha = 0f }
    private val wayOut = Look.text(context, "", 17f).apply {
        gravity = Gravity.CENTER; minHeight = dp(56); setPadding(dp(24), dp(12), dp(24), dp(12)); visibility = GONE
        Look.pressable(this)
    }
    private val waiting = LinearLayout(context).apply {
        orientation = LinearLayout.VERTICAL; gravity = Gravity.CENTER_HORIZONTAL
        addView(line, LinearLayout.LayoutParams(dp(96), dp(20)))
        addView(name, LinearLayout.LayoutParams(-1, -2).apply { topMargin = dp(20); marginStart = dp(24); marginEnd = dp(24) })
    }
    private val stopped = LinearLayout(context).apply { orientation = LinearLayout.VERTICAL; setPadding(dp(24), dp(18), dp(24), dp(32)) }
    private val stoppedScroll = ScrollView(context).apply { isFillViewport = true; isVerticalScrollBarEnabled = false; visibility = GONE; addView(stopped) }
    private val slow = Runnable { name.animate().alpha(1f).setDuration(Look.MOVE_MS).start() }
    private val stuck = Runnable { wayOut.visibility = VISIBLE }

    /** What it covers: takes no focus and is not read out until the surface lifts. */
    var behind: View? = null
    /** Runs when the page comes into view. */
    var lifted: () -> Unit = {}
    /** Whether the waiting line is up (as opposed to a page, or why it cannot open). */
    val opening: Boolean get() = showing && waiting.visibility == VISIBLE

    /** Whether it covers the page, fading or not. */
    val showing: Boolean get() = visibility == VISIBLE && !lifting
    private var lifting = false

    init {
        setBackgroundColor(Look.color(context, R.color.surface))
        isClickable = true
        // Nothing to show until it is told what is opening.
        visibility = GONE
        addView(waiting, LayoutParams(-1, -2, Gravity.CENTER))
        addView(wayOut, LayoutParams(-1, -2, Gravity.BOTTOM).apply { bottomMargin = dp(16) })
        addView(stoppedScroll, LayoutParams(-1, -1))
        accessibilityLiveRegion = ACCESSIBILITY_LIVE_REGION_POLITE
    }

    /** Opening [worker]. Over a page that is already shown it fades in; [covered] runs once the page is hidden. */
    fun opening(worker: String, elsewhere: Action? = null, covered: () -> Unit = {}) {
        val fadeIn = !showing && isLaidOut && Look.motionAllowed()
        stoppedScroll.visibility = GONE; waiting.visibility = VISIBLE; wayOut.visibility = GONE
        name.text = "Opening $worker"; name.animate().cancel(); name.alpha = 0f
        contentDescription = "Opening $worker"
        wayOut.text = elsewhere?.label
        wayOut.setOnClickListener { elsewhere?.run?.invoke() }
        line.weave()
        removeCallbacks(slow); removeCallbacks(stuck)
        postDelayed(slow, NAME_MS)
        if (elsewhere != null) postDelayed(stuck, WAY_OUT_MS)
        animate().cancel(); lifting = false; visibility = VISIBLE; cover(true)
        if (fadeIn) { alpha = 0f; animate().alpha(1f).setDuration(Look.QUICK_MS).withEndAction(covered).start() }
        else { alpha = 1f; covered() }
    }

    /** The page has drawn: the line falls flat and the surface fades off it. */
    fun lift() {
        if (!showing) return
        removeCallbacks(slow); removeCallbacks(stuck)
        lifting = true
        cover(false)
        line.settle()
        val done = Runnable { visibility = GONE; alpha = 1f; lifting = false }
        if (!Look.motionAllowed()) done.run()
        else animate().alpha(0f).setDuration(LIFT_MS).withEndAction(done).start()
        lifted()
    }

    private fun cover(yes: Boolean) {
        behind?.importantForAccessibility = if (yes) IMPORTANT_FOR_ACCESSIBILITY_NO_HIDE_DESCENDANTS else IMPORTANT_FOR_ACCESSIBILITY_AUTO
        descendantFocusability = if (yes) FOCUS_AFTER_DESCENDANTS else FOCUS_BLOCK_DESCENDANTS
    }

    /** Chat cannot open: a sentence, one filled button and plain ways on. */
    fun stopped(title: String, message: String, primary: Action, others: List<Action>) {
        removeCallbacks(slow); removeCallbacks(stuck)
        animate().cancel(); lifting = false; alpha = 1f; visibility = VISIBLE; cover(true)
        contentDescription = null
        waiting.visibility = GONE; wayOut.visibility = GONE
        stopped.removeAllViews()
        stopped.addView(Look.pageTitle(context, title).apply { id = R.id.surfaceTitle }, LinearLayout.LayoutParams(-1, -2))
        stopped.addView(Look.text(context, message, 17f, muted = true).apply { id = R.id.surfaceMessage; setPadding(0, dp(10), 0, dp(24)) },
            LinearLayout.LayoutParams(-1, -2))
        stopped.addView(Look.pill(context, primary.label).apply { setOnClickListener { primary.run() } }, LinearLayout.LayoutParams(-1, -2))
        others.forEachIndexed { index, action ->
            if (index > 0) stopped.addView(Look.hairline(context), LinearLayout.LayoutParams(-1, 1))
            stopped.addView(Look.row(context, action.label).apply { setOnClickListener { action.run() } },
                LinearLayout.LayoutParams(-1, -2).apply { if (index == 0) topMargin = dp(12) })
        }
        stoppedScroll.visibility = VISIBLE
        if (Look.motionAllowed()) { stopped.alpha = 0f; stopped.animate().alpha(1f).setDuration(Look.QUICK_MS).start() }
    }

    override fun onDetachedFromWindow() { removeCallbacks(slow); removeCallbacks(stuck); super.onDetachedFromWindow() }

    companion object {
        /** Opening is usually quicker than this; a name that flashes past says nothing. */
        const val NAME_MS = 1_200L
        const val WAY_OUT_MS = 10_000L
        private const val LIFT_MS = 260L
    }
}

/**
 * When the surface may lift off a loading page. A page that knows the contract says so
 * (`ui-ready`). An older one only reports its own worker bar, or nothing at all: the app
 * looks for its first screen, and a while after the load shows whatever the page has drawn.
 * One that has drawn nothing is not chat: it stays covered ([blank]), and still lifts if it
 * draws after all. Every load starts over, so a late report from the page being replaced
 * cannot uncover the next one. A page may also load itself again, as it does after its worker
 * was updated: [document] starts over for that too, and the surface comes up only if the new
 * document turns out empty. Time off screen does not count ([hidden]).
 *
 * [look] asks the page whether it shows anything at all. [silent]: the page never came.
 */
internal class PageReveal(private val later: (Long, () -> Unit) -> Unit, private val look: ((Boolean) -> Unit) -> Unit,
                          private val blank: () -> Unit, private val silent: () -> Unit, private val lift: () -> Unit) {
    private var load = 0
    private var waiting = false
    private var reports = false
    private var loaded = false
    private var begun = false
    private var away = false
    private var clock = 0
    /** A load has started that is not in view yet. */
    val pending: Boolean get() = waiting
    /** Nobody has said whether this page has drawn, or that it will say so: look. */
    val mustLook: Boolean get() = waiting && !reports
    fun loading() {
        load++
        waiting = true; reports = false; loaded = false; begun = false
        watch()
    }
    /** A new document begins. True when it is not the one [loading] asked for, so everything said of the last one is void. */
    fun document(): Boolean {
        val asked = waiting && !begun
        if (!asked) loading()
        begun = true
        return !asked
    }
    fun stopped() { load++; clock++; waiting = false }
    fun hidden() { clock++; away = true }
    fun resumed() { away = false; if (waiting) watch() }
    fun ready() = reveal(load)
    /** This page knows the contract, so its own report counts and not how it looks. */
    fun willReport() { reports = true }
    fun drewWorkerBar() {
        val mine = load
        later(BAR_MS) { if (mustLook) reveal(mine) }
    }
    fun drew() {
        val mine = load
        later(DREW_MS) { if (mustLook) reveal(mine) }
    }
    /** The document has loaded, but its scripts may still be asking the worker who this is. */
    fun finished() {
        if (loaded) return
        loaded = true
        watch()
    }
    private fun watch() {
        val mine = ++clock
        if (!away) later(if (loaded) FINISHED_MS else LOAD_MS) { judge(mine) }
    }
    private fun reveal(mine: Int) { if (waiting && mine == load) { waiting = false; lift() } }
    /** Time is up: show what there is, or say that nothing came. A page too busy to answer has nothing to show either. */
    private fun judge(mine: Int) {
        var judged = false
        fun verdict(drawn: Boolean) {
            if (judged || !waiting || mine != clock) return
            judged = true
            if (drawn) reveal(load) else if (loaded) blank() else silent()
        }
        if (!waiting || mine != clock) return
        later(ANSWER_MS) { verdict(false) }
        look(::verdict)
    }

    companion object {
        const val BAR_MS = 500L
        const val LOOK_MS = 100L
        const val DREW_MS = 150L
        /** Nothing said or seen by now: show the page as it is, if it is anything, before the way out appears. */
        const val FINISHED_MS = 8_000L
        /** How long the page itself may take to load. */
        const val LOAD_MS = 30_000L
        const val ANSWER_MS = 1_000L
    }
}
