package com.hobbycoders.aishuffle.account

import android.content.Context
import android.content.Intent
import android.webkit.CookieManager
import android.webkit.WebStorage
import com.hobbycoders.aishuffle.data.ServerStore
import com.hobbycoders.aishuffle.model.Server
import kotlinx.coroutines.suspendCancellableCoroutine
import org.json.JSONObject
import kotlin.coroutines.resume

class AccountRepository(private val context: Context) {
    val store = AccountStore(context)
    private val servers = ServerStore.get(context)
    /** [forgetInstall] only for an explicit sign-out, deletion or revocation (see [AccountStore.beginSignIn]). */
    suspend fun clearLocal(forgetInstall: Boolean = false) {
        store.clear(forgetInstall)
        com.hobbycoders.aishuffle.tools.DeviceToolsRuntime.stop()
        servers.removeAccountServers()
        com.hobbycoders.aishuffle.push.NeedsYouNotifications.prune(context)
        context.sendBroadcast(Intent(ACTION_CLEARED).setPackage(context.packageName))
        WebStorage.getInstance().deleteAllData()
        suspendCancellableCoroutine<Unit> { c -> CookieManager.getInstance().removeAllCookies { CookieManager.getInstance().flush(); if (c.isActive) c.resume(Unit) } }
    }
    suspend fun accept(hub: String, result: JSONObject) {
        val session = AccountSession.parse(hub, result)
        require(session.deviceId == store.installId) { "The hub returned authorization for another device. Pair this phone again." }
        clearLocal()
        store.save(session)
    }
    suspend fun sync(onlyServerId: String? = null) {
        val session = store.session() ?: throw IllegalStateException("Sign in to sync your servers.")
        val list = HubClient.call(session.hub, "/v1/servers", token = session.token).getJSONArray("servers")
        check(store.matches(session)) { "Account changed. Sign in again." }
        val saved = servers.getAll()
        val listed = (0 until list.length()).map { i ->
            val item = list.getJSONObject(i)
            val id = HubClient.segment(item.getString("id"))
            val url = PairingInput.origin(item.getString("url"))
            AccountWorkerCache.listed(saved, session, id, item.getString("name"), url)
        }
        check(store.matches(session)) { "Account changed. Sign in again." }
        // The authenticated registry proves membership, independently of whether
        // an offline/reconnecting worker can issue this phone a new key right now.
        val current = servers.replaceAccountServers(listed)
        if (saved.any { it.accountId != null && servers.getById(it.id) == null }) workersRemoved()
        val candidates = current.filter { onlyServerId == null || it.hubServerId == onlyServerId }
        AccountWorkerSync.authorizePending(candidates, { store.matches(session) }, { authorized ->
            check(servers.replaceKey(authorized.copy(apiKey = ""), authorized.apiKey) != null) {
                "This worker changed or its credential could not be saved. Sync again."
            }
        }) { pending ->
            val id = requireNotNull(pending.hubServerId)
            val ticket = HubClient.call(session.hub, "/v1/servers/$id/tickets", "POST", token = session.token).getString("ticket")
            // This request has NO account Authorization header. Only a one-use ticket crosses origins.
            val enrolled = WorkerEnrollment.request(pending.name) {
                HubClient.call(pending.baseUrl, "/api/v1/mobile/hub/enroll", "POST", JSONObject().put("ticket", ticket)
                    .put("device_info", HubClient.device(session.deviceId).put("capabilities", JSONObject().put("supports_push", false)))
                    .put("install_proof", store.installProof(id)))
            }
            require(enrolled.getString("device_id") == session.deviceId) { "Server returned the wrong device identity. Contact its administrator." }
            require(enrolled.getString("api_key").startsWith("aim_")) { "Server returned an unsupported device key." }
            pending.copy(apiKey = enrolled.getString("api_key"))
        }
    }
    suspend fun remove(server: Server): Boolean {
        val session = store.session()
        return AccountWorkerRemoval.remove(server, session,
            { session != null && store.matches(session) }, { servers.remove(it); workersRemoved() })
    }
    /** What is left of a removed worker goes with it: its notifications, and a chat or call still open on it. */
    private fun workersRemoved() {
        com.hobbycoders.aishuffle.push.NeedsYouNotifications.prune(context)
        context.sendBroadcast(Intent(ACTION_WORKERS_REMOVED).setPackage(context.packageName))
    }
    suspend fun link(server: Server) {
        val session = store.session() ?: throw IllegalStateException("Sign in before sharing a server.")
        val registered = store.pendingLink(server.id, session)?.getJSONObject("registration")
            ?: HubClient.call(session.hub, "/v1/servers", "POST", JSONObject().put("name", server.name).put("url", server.baseUrl), session.token).also {
                check(store.matches(session)) { "Account changed. Sign in again." }
                store.savePendingLink(server.id, session, it)
            }
        val id = HubClient.segment(registered.getString("id"))
        val current = when (val result = com.hobbycoders.aishuffle.net.ApiClient.currentServer(server)) {
            is com.hobbycoders.aishuffle.net.ApiResult.Success -> result.data
            is com.hobbycoders.aishuffle.net.ApiResult.Failure -> throw IllegalStateException(result.message)
            com.hobbycoders.aishuffle.net.ApiResult.NeedsCfAccess -> throw IllegalStateException("Cloudflare Access credentials are required for this worker.")
        }
        check(store.matches(session)) { "Account changed. Sign in again." }
        HubClient.call(current.baseUrl, "/api/v1/mobile/hub/link", "POST", JSONObject().put("hub_url", session.hub).put("server_id", id).put("server_secret", registered.getString("server_secret")), current.apiKey)
        store.clearPendingLink(server.id)
    }
    suspend fun lookupWorker(code: String): JSONObject {
        val session = store.session() ?: throw IllegalStateException("Sign in to add this worker to your account.")
        return HubClient.call(session.hub, "/v1/worker-links/lookup", "POST",
            JSONObject().put("code", PairingInput.workerCode(code)), session.token).also {
            check(store.matches(session)) { "Account changed. Sign in again." }
        }
    }
    suspend fun approveWorker(code: String): String {
        val session = store.session() ?: throw IllegalStateException("Sign in to add this worker to your account.")
        val result = HubClient.call(session.hub, "/v1/worker-links/approve", "POST",
            JSONObject().put("code", PairingInput.workerCode(code)), session.token)
        check(store.matches(session)) { "Account changed. Sign in again." }
        return HubClient.segment(result.getString("id"))
    }
    suspend fun workerAvailable(id: String): Boolean {
        val session = store.session() ?: throw IllegalStateException("Sign in again.")
        val list = HubClient.call(session.hub, "/v1/servers", token = session.token).getJSONArray("servers")
        check(store.matches(session)) { "Account changed. Sign in again." }
        return (0 until list.length()).any { list.getJSONObject(it).getString("id") == id }
    }
    companion object {
        const val ACTION_CLEARED = "com.hobbycoders.aishuffle.ACCOUNT_CLEARED"
        const val ACTION_WORKERS_REMOVED = "com.hobbycoders.aishuffle.WORKERS_REMOVED"
    }
}
