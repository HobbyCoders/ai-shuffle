package com.hobbycoders.aishuffle.ui

import android.app.Activity
import android.content.Context
import android.content.Intent
import com.hobbycoders.aishuffle.model.Server

/**
 * Every way between the phone UI and the app's own pages, in one place.
 *
 * The page can only open a native page (MobileUi.SHELL_BRIDGE); signing in or out,
 * approving a device, removing a pairing and phone tools happen there, by hand.
 */
internal object ShellNavigation {
    /** The page a `shuffleShell` message opens, or null when it is not a navigation. */
    fun intent(context: Context, message: MobileUi.ShellMessage?): Intent? = when (message) {
        MobileUi.ShellMessage.OpenWorkers -> thisPhone(context, PhoneSection.WORKERS)
        is MobileUi.ShellMessage.OpenAppSettings -> thisPhone(context, message.section)
        MobileUi.ShellMessage.AddWorker -> addWorker(context)
        else -> null
    }

    /** "This phone" (account, workers, tools), above chat; Back returns to chat. */
    fun thisPhone(context: Context, section: PhoneSection = PhoneSection.TOP): Intent = Intent(context, ThisPhoneActivity::class.java)
        .addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP).putExtra(ThisPhoneActivity.EXTRA_SECTION, section.wire)

    fun addWorker(context: Context): Intent = Intent(context, AddServerActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP)

    /** Opens [server]'s chat in place of whatever is open, or returns to the page that has its live call. */
    fun openChat(from: Activity, server: Server, picked: Boolean, notice: String? = null) {
        if (!ChatActivity.returnToCall(from, server.id)) from.startActivity(chat(from, server, picked, notice))
    }

    /**
     * Chat on [server], replacing whatever is open; go through [openChat], which spares a live call. [picked]: the owner chose it by hand, so
     * chat never moves on to another worker by itself. [notice] is said once the page shows.
     */
    fun chat(context: Context, server: Server, picked: Boolean, notice: String? = null): Intent = Intent(context, ChatActivity::class.java)
        .putExtra(ChatActivity.EXTRA_SERVER_ID, server.id).putExtra(ChatActivity.EXTRA_PICKED, picked)
        .apply { if (!notice.isNullOrBlank()) putExtra(ChatActivity.EXTRA_NOTICE, notice) }
        .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TASK or Intent.FLAG_ACTIVITY_NO_ANIMATION)

    /**
     * From one chat to another. In the same task, so the old chat's loading surface stays up until
     * the new one draws: a new task would put Android's empty starting window between them.
     */
    fun switchChat(from: Activity, server: Server, picked: Boolean, notice: String? = null) {
        if (!ChatActivity.returnToCall(from, server.id)) from.startActivity(chat(from, server, picked, notice).setFlags(Intent.FLAG_ACTIVITY_NO_ANIMATION))
        from.finish()
        @Suppress("DEPRECATION") from.overridePendingTransition(0, 0)
    }

    /** Start over: chat on the last-used worker, or Welcome. After sign-in, sign-out, a removal or a deleted account. */
    fun restart(context: Context, notice: String? = null, authExpired: Boolean = false): Intent = Intent(context, LaunchActivity::class.java)
        .putExtra(LaunchActivity.EXTRA_AUTH_EXPIRED, authExpired)
        .apply { if (!notice.isNullOrBlank()) putExtra(LaunchActivity.EXTRA_NOTICE, notice) }
        .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TASK or Intent.FLAG_ACTIVITY_NO_ANIMATION)
}

/** The parts of "This phone" a page may ask for (`app-settings` `section`). Unknown ones open the top. */
enum class PhoneSection(val wire: String) {
    TOP(""), ACCOUNT("account"), WORKERS("workers"), TOOLS("tools");

    companion object { fun of(value: Any?): PhoneSection = entries.firstOrNull { it.wire == value && it != TOP } ?: TOP }
}
