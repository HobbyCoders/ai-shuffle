package com.hobbycoders.aishuffle.push

import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import com.hobbycoders.aishuffle.R
import com.hobbycoders.aishuffle.account.AccountStore
import com.hobbycoders.aishuffle.data.ServerStore
import com.hobbycoders.aishuffle.model.Server
import com.hobbycoders.aishuffle.ui.ChatActivity
import org.json.JSONObject

/**
 * The single Needs you channel. Receipts are committed BEFORE display.
 *
 * An alert from the owner's agent shows the text its worker gives
 * ([AgentNoticeFetcher], at most 5 seconds) on the unlocked notification, and
 * fixed words on the lock screen; anything else, or a worker that cannot be
 * reached, shows [FIXED_TEXT]. The notification has no action buttons.
 */
internal object NeedsYouNotifications {
    const val CHANNEL = "needs-you"
    const val FIXED_TEXT = "A chat needs you"
    /** The post id whose card the opened conversation scrolls to. */
    const val EXTRA_FOCUS = "push_focus"
    private const val PREFS = "needs_you_push"
    private const val TAG_PREFIX = "needs-you:"
    private fun prefs(context: Context) = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
    fun channel(context: Context) {
        context.getSystemService(NotificationManager::class.java).createNotificationChannel(
            NotificationChannel(CHANNEL, "Needs you", NotificationManager.IMPORTANCE_HIGH).apply {
                description = "Only chats waiting for your input or action"
                lockscreenVisibility = android.app.Notification.VISIBILITY_PRIVATE
            })
    }
    fun authorized(context: Context, server: Server): Boolean {
        if (server.needsAccountAuthorization || server.apiKey.isBlank()) return false
        if (server.accountId == null) return true
        val account = AccountStore(context).session() ?: return false
        return server.accountId == account.accountId && server.hubUrl == account.hub
    }
    fun bind(context: Context, worker: String, server: Server) {
        if (!AttentionCommand.validId(worker)) return
        prefs(context).edit().putString("worker:$worker", JSONObject().put("server", server.id)
            .put("device", server.deviceId).put("origin", server.baseUrl).toString()).commit()
    }
    fun server(context: Context, worker: String): Server? {
        if (!AttentionCommand.validId(worker)) return null
        val mapping = runCatching { JSONObject(prefs(context).getString("worker:$worker", "")!!) }.getOrNull() ?: return null
        return ServerStore.get(context).getById(mapping.optString("server"))?.takeIf {
            it.deviceId == mapping.optString("device") && it.baseUrl == mapping.optString("origin") && authorized(context, it)
        }
    }
    /**
     * Not synchronized: the text is fetched outside the lock, so a slow worker
     * never holds up another chat's push. [display] orders them by version.
     * A version already shown (a push-state resync) asks the worker nothing.
     * The worker may be removed or signed out meanwhile: the binding is checked
     * again under the lock [prune] takes, so nothing is shown after that.
     * [fetch] stays the last parameter, so a trailing lambda is always the fetch.
     */
    fun receive(context: Context, data: Map<String, String>,
                serverFor: (Context, String) -> Server? = { c, worker -> server(c, worker) },
                fetch: (Server, AttentionCommand) -> AgentNotice? = { server, command -> AgentNoticeFetcher.fetch(server, command) }) {
        val command = AttentionCommand.parse(data, System.currentTimeMillis() / 1000) ?: return
        if (AttentionPolicy.apply(receipt(context, command.session), command) == null) return
        val server = serverFor(context, command.worker) ?: return
        val notice = if (command.action == "clear") null else fetch(server, command)
        synchronized(this) {
            if (serverFor(context, command.worker)?.id == server.id) display(context, command, server, notice)
        }
    }
    private fun receipt(context: Context, session: String): AttentionReceipt {
        val old = runCatching { JSONObject(prefs(context).getString("receipt:$session", "{}")!!) }.getOrDefault(JSONObject())
        return AttentionReceipt(old.optLong("version"), old.optString("episode"))
    }
    @Synchronized
    internal fun display(context: Context, command: AttentionCommand, server: Server, notice: AgentNotice? = null) {
        val prefs = prefs(context)
        val key = "receipt:${command.session}"
        val decision = AttentionPolicy.apply(receipt(context, command.session), command) ?: return
        // Disk failure must not allow a display whose receipt will be lost on restart.
        if (!prefs.edit().putString(key, JSONObject().put("version", decision.receipt.version)
                .put("episode", decision.receipt.episode).put("worker", command.worker).toString()).commit()) return
        val manager = NotificationManagerCompat.from(context)
        val tag = TAG_PREFIX + command.session
        if (!decision.show) { manager.cancel(tag, 0); return }
        channel(context)
        if (!manager.areNotificationsEnabled()) return
        val tap = Intent(context, ChatActivity::class.java).putExtra(ChatActivity.EXTRA_SERVER_ID, server.id)
            .putExtra("push_worker_id", command.worker).putExtra("push_session_id", command.session)
            .putExtra(EXTRA_FOCUS, notice?.focus)
            .setData(android.net.Uri.parse("shuffle-attention:${command.session}"))
        val intent = PendingIntent.getActivity(context, 0, tap, PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE)
        // For a NEW episode, remove the previous notification so onlyAlertOnce
        // doesn't suppress its first alert. All updates/retries remain silent.
        if (decision.alert) manager.cancel(tag, 0)
        // The lock screen shows only this: fixed words, no name or mail text.
        val lockScreen = NotificationCompat.Builder(context, CHANNEL).setSmallIcon(R.drawable.ic_shuffle)
            .setContentTitle("AI Shuffle").setContentText(AgentNotice.publicText(notice?.kind)).build()
        val text = notice?.body ?: command.body
        try {
            manager.notify(tag, 0, NotificationCompat.Builder(context, CHANNEL)
                .setSmallIcon(R.drawable.ic_shuffle).setContentTitle(notice?.title ?: "AI Shuffle").setContentText(text)
                .apply { if (notice != null) setStyle(NotificationCompat.BigTextStyle().bigText(text)) }
                .setContentIntent(intent).setAutoCancel(true).setOnlyAlertOnce(true)
                .setSilent(!decision.alert).setVisibility(NotificationCompat.VISIBILITY_PRIVATE)
                .setPublicVersion(lockScreen)
                .build())
        } catch (_: SecurityException) { /* Permission can be revoked between check and display. */ }
    }
    fun cancelMissing(context: Context, worker: String, sessions: Set<String>) {
        val manager = context.getSystemService(NotificationManager::class.java)
        val prefs = prefs(context)
        manager.activeNotifications.filter { it.tag?.startsWith(TAG_PREFIX) == true }.forEach {
            val session = it.tag.removePrefix(TAG_PREFIX)
            val receipt = runCatching { JSONObject(prefs.getString("receipt:$session", "{}")!!) }.getOrNull()
            if (receipt?.optString("worker") == worker && session !in sessions) manager.cancel(it.tag, it.id)
        }
    }
    @Synchronized
    fun prune(context: Context) {
        val prefs = prefs(context)
        prefs.all.keys.filter { it.startsWith("worker:") }.forEach {
            val worker = it.removePrefix("worker:")
            if (server(context, worker) == null) cancelMissing(context, worker, emptySet())
        }
    }
}
