package com.hobbycoders.aishuffle.data

import android.content.Context
import android.content.SharedPreferences
import androidx.security.crypto.EncryptedSharedPreferences
import androidx.security.crypto.MasterKey
import com.hobbycoders.aishuffle.model.Server
import org.json.JSONArray

/**
 * Persists the list of connected [Server]s in [EncryptedSharedPreferences],
 * backed by a Keystore master key. The list is serialized to a JSON array under
 * a single key.
 */
class ServerStore private constructor(private val prefs: SharedPreferences) {

    /** Returns all saved servers, in insertion order. */
    @Synchronized
    fun getAll(): List<Server> {
        val raw = prefs.getString(KEY_SERVERS, null) ?: return emptyList()
        return runCatching {
            val arr = JSONArray(raw)
            (0 until arr.length()).map { Server.fromJson(arr.getJSONObject(it)) }
        }.getOrDefault(emptyList())
    }

    fun getById(id: String): Server? = getAll().firstOrNull { it.id == id }

    /** The worker most recently opened in chat; a launch opens it straight away. */
    var lastUsedServerId: String?
        get() = prefs.getString(KEY_LAST_USED, null)
        set(value) { prefs.edit().putString(KEY_LAST_USED, value).apply() }
    @Synchronized
    fun markUsed(id: String) {
        val savedIds = getAll().map { it.id }.toSet()
        val recent = (listOf(id) + recentIds()).distinct().filter { it in savedIds }
        prefs.edit().putString(KEY_LAST_USED, id).putString(KEY_RECENT, JSONArray(recent).toString()).apply()
    }

    /** Full last-used order; older installs retain their last-used-then-insertion fallback. */
    fun orderedByRecentUse(servers: List<Server>): List<Server> {
        val order = recentIds().withIndex().associate { it.value to it.index }
        return servers.sortedBy { order[it.id] ?: Int.MAX_VALUE }
    }

    private fun recentIds(): List<String> {
        val history = runCatching {
            val array = JSONArray(prefs.getString(KEY_RECENT, "[]"))
            (0 until array.length()).map { array.getString(it) }
        }.getOrDefault(emptyList())
        return (listOfNotNull(lastUsedServerId) + history).distinct()
    }

    var selectedToolsServerId: String?
        get() = prefs.getString("selected_tools_server", null)
        set(value) { prefs.edit().putString("selected_tools_server", value).commit() }
    fun selectedToolsServer(): Server? = selectedToolsServerId?.let(::getById)?.takeUnless { it.needsAccountAuthorization }

    /**
     * What a worker calls itself, learned when its chat opens. Kept beside the saved entry: that
     * holds the name this app shows, and a changed entry would read as a changed worker.
     */
    fun workerName(id: String): String? = prefs.getString(KEY_NAME + id, null)
    @Synchronized
    fun setWorkerName(id: String, name: String?) {
        if (getById(id) != null) prefs.edit().putString(KEY_NAME + id, name).apply()
    }

    /** Adds a server (or replaces one with the same id). */
    @Synchronized
    fun add(server: Server) {
        val updated = getAll().filterNot { it.id == server.id } + server
        save(updated)
    }

    /** Replaces an existing server (matched by id). No-op if not present. */
    @Synchronized
    fun update(server: Server) {
        val current = getAll()
        if (current.none { it.id == server.id }) return
        save(current.map { if (it.id == server.id) server else it })
    }

    @Synchronized
    fun remove(id: String) {
        save(getAll().filterNot { it.id == id })
        prefs.edit().remove(KEY_NAME + id).apply()
        if (lastUsedServerId == id) lastUsedServerId = null
        if (selectedToolsServerId == id) selectedToolsServerId = null
    }

    @Synchronized
    fun removeAccountServers() { save(com.hobbycoders.aishuffle.account.AccountBoundary.directOnly(getAll())) }

    @Synchronized
    fun replaceAccountServers(servers: List<Server>): List<Server> {
        val saved = getAll()
        val current = com.hobbycoders.aishuffle.account.AccountWorkerCache.reconcile(saved, servers)
        if (!save(com.hobbycoders.aishuffle.account.AccountBoundary.directOnly(saved) + current)) {
            save(saved)
            error("Could not save the worker list. Your saved connections have been kept; retry syncing.")
        }
        return current
    }

    @Synchronized
    internal fun replaceKey(expected: Server, key: String, renewal: Boolean = false): Server? {
        val saved = getAll()
        val current = saved.firstOrNull { it.id == expected.id } ?: return null
        if (!com.hobbycoders.aishuffle.net.DeviceKeyRenewal.sameIdentity(current, expected) || current.apiKey != expected.apiKey)
            return null
        val epoch = if (!renewal) null else if (key == current.apiKey) current.keyEpoch else current.authorizationEpoch
        val replacement = current.copy(apiKey = key, keyEpoch = epoch)
        if (save(saved.map { if (it.id == current.id) replacement else it })) return replacement
        // SharedPreferences updates memory even when disk commit fails. Restore
        // the previous snapshot so a retry does not treat that key as durable.
        save(saved)
        return null
    }

    private fun save(servers: List<Server>): Boolean {
        val arr = JSONArray()
        servers.forEach { arr.put(it.toJson()) }
        return prefs.edit().putString(KEY_SERVERS, arr.toString()).commit()
    }

    companion object {
        private const val PREFS_NAME = "ai_shuffle_secure_prefs"
        private const val KEY_SERVERS = "servers"
        private const val KEY_LAST_USED = "last_used_server"
        private const val KEY_RECENT = "recently_used_servers"
        private const val KEY_NAME = "worker_name:"

        @Volatile
        private var instance: ServerStore? = null

        fun get(context: Context): ServerStore {
            return instance ?: synchronized(this) {
                instance ?: build(context.applicationContext).also { instance = it }
            }
        }

        private fun build(appContext: Context): ServerStore {
            val masterKey = MasterKey.Builder(appContext)
                .setKeyScheme(MasterKey.KeyScheme.AES256_GCM)
                .build()
            val prefs = EncryptedSharedPreferences.create(
                appContext,
                PREFS_NAME,
                masterKey,
                EncryptedSharedPreferences.PrefKeyEncryptionScheme.AES256_SIV,
                EncryptedSharedPreferences.PrefValueEncryptionScheme.AES256_GCM,
            )
            return ServerStore(prefs).also { store ->
                com.hobbycoders.aishuffle.net.ApiClient.installCredentialStore(store::getById) { expected, key ->
                    store.replaceKey(expected, key, renewal = true)
                }
            }
        }
    }
}
