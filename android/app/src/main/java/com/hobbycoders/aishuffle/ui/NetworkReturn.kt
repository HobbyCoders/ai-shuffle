package com.hobbycoders.aishuffle.ui

import android.content.Context
import android.net.ConnectivityManager
import android.net.Network
import android.os.Handler
import android.os.Looper
import com.hobbycoders.aishuffle.presence.WorkerPresenceMonitor

/** Tells a waiting screen that this phone is on a network again, or on another one. */
internal class NetworkReturn(context: Context, private val changed: () -> Unit) {
    private val app = context.applicationContext
    private val manager = app.getSystemService(ConnectivityManager::class.java)
    private val main = Handler(Looper.getMainLooper())
    private var known: String? = null
    private var callback: ConnectivityManager.NetworkCallback? = null

    /** [since]: the network in use when the wait began. */
    fun start(since: String? = WorkerPresenceMonitor.network(app).id) {
        if (callback != null) return
        known = since
        val listener = object : ConnectivityManager.NetworkCallback() {
            // Registering reports the network already in use once; that is not news.
            override fun onAvailable(network: Network) {
                main.post { if (callback === this && network.toString() != known) { known = network.toString(); changed() } }
            }
            override fun onLost(network: Network) { main.post { if (callback === this) known = null } }
        }
        callback = listener
        runCatching { manager.registerDefaultNetworkCallback(listener) }.onFailure { callback = null }
    }

    fun stop() {
        callback?.let { runCatching { manager.unregisterNetworkCallback(it) } }
        callback = null
    }
}
