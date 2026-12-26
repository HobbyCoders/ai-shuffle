package com.hobbycoders.aishuffle.ui

import com.hobbycoders.aishuffle.account.PairingInput
import org.json.JSONArray
import org.json.JSONObject
import java.net.URI

/**
 * The phone UI, served by the paired worker at `/mobile/`.
 *
 * `mobile/` at the repository root builds it; every worker ships it beside the
 * desktop UI (app/mobile_ui.py), so a UI change reaches this app with a worker
 * update and never needs a new APK. The app owns only the native side: pairing,
 * phone tools, permissions and the bridge described by [BRIDGE_VERSION],
 * [CAPABILITIES] and [SHELL_BRIDGE]. The paired session reaches the page as a Bearer token through
 * [bootstrapScript], installed before any page script runs (contract:
 * frontend/src/lib/api/runtime.ts). See docs/mobile-desktop-ui-split.md.
 */
object MobileUi {
    /** Path the worker serves the phone UI under (the build's `paths.base` plus `/`). */
    const val PATH = "/mobile/"

    /**
     * Version of the native bridge this app offers the page. Bump it when a
     * capability changes shape; add a capability name when one is added, so a
     * newer worker UI can tell an older app apart and degrade.
     */
    const val BRIDGE_VERSION = 1

    /**
     * The page reports its call's state (`voice-call-state`) and answers the
     * [voiceCallEventScript] commands, so a call keeps running behind the lock
     * screen with an ongoing notification (VoiceCallService).
     */
    const val VOICE_CALL_CONTROLS = "voice-call-controls"

    /**
     * The shell opens "This phone" (account, workers, phone tools, sign out) above
     * chat on `{"type":"app-settings"}`. Older builds without this capability keep
     * the page's Workers fallback until a minimum supporting build is enforced.
     */
    const val APP_SETTINGS = "app-settings"

    /**
     * The shell tells the page which workers this phone can open and whether each
     * answers ([workersEventScript]), and connects to one of them by its id. With it
     * come `ui-ready`, `add-worker` and the `section` of `app-settings`.
     */
    const val WORKER_LIST = "worker-list"
    /** Asked of a page too old to send `ui-ready`: every screen has a title or a composer, its own loading line neither. */
    const val HAS_DRAWN = "!!document.querySelector('h1,textarea,button')"
    /** Whether the page shows anything at all, if only its own loading line. False while no script of it has run. */
    const val HAS_CONTENT = "[...(document.body?.querySelectorAll('*') ?? [])].some((e) => { const box = e.getBoundingClientRect(); return box.width > 1 && box.height > 1; })"
    /**
     * Asked before a notice [height] dp tall goes over the page: how much of the page's height
     * its bottom bar or composer takes, and a headline standing right above that. Null when it
     * has none in view.
     */
    fun bottomTaken(height: Int): String = """(() => {
        const page = innerHeight, need = $height + ${2 * ChatScreenLayout.GAP_DP};
        const seen = (query) => [...document.querySelectorAll(query)].map((element) => {
            const box = element.getBoundingClientRect(), top = Math.max(box.top, 0), bottom = Math.min(box.bottom, page);
            const over = bottom > top && document.elementFromPoint(box.left + box.width / 2, (top + bottom) / 2);
            return over && element.contains(over) ? box : null;
        }).filter(Boolean);
        const bars = seen('[data-thumb-bar],.input-slot').map((box) => box.top);
        if (!bars.length) return null;
        let top = Math.min(...bars);
        for (const box of seen('h1').sort((a, b) => b.top - a.top)) if (box.bottom > top - need && box.top < top) top = box.top;
        return (page - top) / page;
    })()"""
    val CAPABILITIES = listOf("file-save", "file-chooser", "microphone", "device-tools", "voice-routing", VOICE_CALL_CONTROLS,
        WorkerSwitch.CAPABILITY, APP_SETTINGS, WORKER_LIST)

    /**
     * Web-message bridge the page uses to tell the shell about its own chrome
     * (`window.shuffleShell.postMessage(json)`), scoped like `shuffleFileSave`
     * to the top-level phone UI page. Messages ([shellMessage]):
     *  - `{"type":"worker-bar","shown":true|false}`: the page draws its own
     *    "Connected to" bar, so the shell hides its worker-name bar. The shell
     *    shows its bar until told, so an older worker UI keeps it.
     *  - `{"type":"ui-ready"}`: the page has drawn; the loading surface lifts.
     *  - `{"type":"worker-list"}`: send the workers now and keep them current while
     *    this page is shown ([WORKER_LIST]).
     *  - `{"type":"connect","worker":"<id>"}`: connect to that worker of the list.
     *  - `{"type":"add-worker"}`: open the native page that links a worker.
     *  - `{"type":"app-settings","section":"account"|"workers"|"tools"}`: open "This
     *    phone" at that section; without a known one, at the top ([APP_SETTINGS]).
     *  - `{"type":"workers"}` (pages from before [WORKER_LIST]): "This phone" at Workers.
     *
     * The page can only open these pages. Signing in or out, approving a device,
     * removing a pairing and turning on phone tools are done there, by hand.
     *  - `{"type":"voice-call","active":true|false}`: a call started or ended
     *    (headset routing and the call's foreground service follow it).
     *  - `{"type":"voice-call-state","status":"connecting"|"live"|"reconnecting",
     *    "muted":true|false,"since":<epoch ms>,"title":"…"}`: the live call's
     *    state for its notification ([VOICE_CALL_CONTROLS]). Ignored when no call
     *    is active, so a late update never restarts an ended call.
     */
    const val SHELL_BRIDGE = "shuffleShell"
    private const val MAX_SHELL_MESSAGE = 256

    sealed class ShellMessage {
        data class WorkerBar(val shown: Boolean) : ShellMessage()
        data class VoiceCall(val active: Boolean) : ShellMessage()
        data class VoiceCallState(val status: String, val muted: Boolean, val since: Long?, val title: String?) : ShellMessage()
        object UiReady : ShellMessage()
        object WorkerList : ShellMessage()
        data class Connect(val worker: String) : ShellMessage()
        object AddWorker : ShellMessage()
        object OpenWorkers : ShellMessage()
        data class OpenAppSettings(val section: PhoneSection) : ShellMessage()
    }

    /** Parses one `shuffleShell` message; null for anything unknown or malformed. */
    fun shellMessage(raw: String?): ShellMessage? {
        if (raw == null || raw.length > MAX_SHELL_MESSAGE) return null
        val json = runCatching { JSONObject(raw) }.getOrNull() ?: return null
        return when (json.optString("type")) {
            "worker-bar" -> (json.opt("shown") as? Boolean)?.let { ShellMessage.WorkerBar(it) }
            "workers" -> ShellMessage.OpenWorkers
            APP_SETTINGS -> ShellMessage.OpenAppSettings(PhoneSection.of(json.opt("section")))
            "ui-ready" -> ShellMessage.UiReady
            WORKER_LIST -> ShellMessage.WorkerList
            "connect" -> (json.opt("worker") as? String)?.takeIf { it.isNotBlank() && it.length <= MAX_WORKER_ID }?.let { ShellMessage.Connect(it) }
            "add-worker" -> ShellMessage.AddWorker
            "voice-call" -> (json.opt("active") as? Boolean)?.let { ShellMessage.VoiceCall(it) }
            "voice-call-state" -> voiceCallState(json)
            else -> null
        }
    }

    private const val MAX_WORKER_ID = 128

    /** One worker as the page sees it: never its key, this phone's device id or the account. */
    internal data class ListedWorker(val id: String, val name: String, val online: Boolean?, val current: Boolean,
                                     val authorized: Boolean, val origin: String?) {
        companion object {
            /**
             * A direct pairing's address stays here; the page already knows its account's own from its
             * directory. [name] comes from [WorkerNames.forPage]: a pairing is saved under its address.
             */
            fun of(server: com.hobbycoders.aishuffle.model.Server, name: String, online: Boolean?, current: Boolean) = ListedWorker(
                server.id, name, online, current, authorized = server.apiKey.isNotBlank(),
                origin = if (server.accountId == null) null else runCatching { PairingInput.origin(server.baseUrl) }.getOrNull())
        }
    }

    /** `shuffleworkers`: the workers this phone can open, most recently used first. */
    internal fun workersEventScript(workers: List<ListedWorker>): String = event("shuffleworkers",
        JSONObject().put("workers", JSONArray(workers.map {
            JSONObject().put("id", it.id).put("name", it.name).put("online", it.online ?: JSONObject.NULL)
                .put("current", it.current).put("authorized", it.authorized).put("origin", it.origin ?: JSONObject.NULL)
        })))

    /** `shuffleconnect`: how the page's own request to connect to [worker] went. A null [refusal] means it is on its way. */
    internal fun connectEventScript(worker: String, refusal: String?): String = event("shuffleconnect",
        JSONObject().put("worker", worker).put("state", if (refusal == null) "connecting" else "refused")
            .apply { if (refusal != null) put("message", refusal) })

    /**
     * Opens [session] in the page as it stands, as its own notification list does: no reload, so a
     * call goes on. [post] is the agent post to scroll to; a page that does not know it opens the chat.
     */
    internal fun openSessionScript(session: String, post: String? = null): String = event("open-session", JSONObject().put("sessionId", session)
        .apply { if (com.hobbycoders.aishuffle.push.AgentNotice.validFocus(post)) put("focus", post) })

    /** JSON is a JavaScript expression once these two line separators are escaped too. */
    private fun event(name: String, detail: JSONObject): String = "window.dispatchEvent(new CustomEvent(${JSONObject.quote(name)}, " +
        "{ detail: ${detail.toString().replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")} }))"

    private val CALL_STATUSES = setOf("connecting", "live", "reconnecting")
    const val MAX_CALL_TITLE = 60

    private fun voiceCallState(json: JSONObject): ShellMessage.VoiceCallState? {
        val status = json.opt("status") as? String ?: return null
        val muted = json.opt("muted") as? Boolean ?: return null
        if (status !in CALL_STATUSES) return null
        val since = (json.opt("since") as? Number)?.toLong()?.takeIf { it > 0 }
        val title = (json.opt("title") as? String)?.filterNot { it.isISOControl() }?.trim()?.take(MAX_CALL_TITLE)?.ifBlank { null }
        return ShellMessage.VoiceCallState(status, muted, since, title)
    }

    /** What the call notification asks the page to do (`shufflevoicecall` event `detail.command`). */
    enum class VoiceCallCommand(val wire: String) { MUTE("mute"), UNMUTE("unmute"), HANGUP("hangup"), NOTIFICATIONS_OFF("notifications-off") }

    /** Dispatches one call command into the page; the page's own call code acts on it. */
    fun voiceCallEventScript(command: VoiceCallCommand): String =
        "window.dispatchEvent(new CustomEvent('shufflevoicecall', { detail: { command: ${JSONObject.quote(command.wire)} } }))"

    /** The document the chat WebView loads from a worker. */
    fun indexUrl(base: String): String = PairingInput.origin(base) + PATH

    /**
     * Whether `url` is the phone UI on this worker: same origin, path `/mobile`
     * or below. The only documents the chat WebView may show, and the only ones
     * that get the session or a native capability.
     */
    fun isUiUrl(base: String, url: String?): Boolean = url != null && runCatching {
        val path = URI(url).rawPath.orEmpty()
        PairingInput.sameOrigin(base, url) && (path == PATH.removeSuffix("/") || path.startsWith(PATH)) &&
            !path.split('/').any { it == ".." || it.equals("%2e%2e", true) }
    }.getOrDefault(false)

    /**
     * Document-start script installing `window.__SHUFFLE_MOBILE__`. WebView
     * scopes it to the worker's origin; the guard keeps it to the top-level
     * phone UI page, never a frame or another worker page.
     */
    fun bootstrapScript(apiOrigin: String, token: String, version: String?, deviceName: String?, sendCookies: Boolean,
                        capabilities: List<String> = CAPABILITIES): String {
        val config = JSONObject().put("apiOrigin", PairingInput.origin(apiOrigin)).put("token", token).put("sendCookies", sendCookies)
        if (!version.isNullOrBlank()) config.put("version", version.trim())
        if (!deviceName.isNullOrBlank()) config.put("deviceName", deviceName.trim())
        config.put("native", JSONObject().put("platform", "android").put("bridge", BRIDGE_VERSION).put("capabilities", JSONArray(capabilities)))
        return "if (window.top === window && location.pathname.indexOf(${JSONObject.quote(PATH)}) === 0) { window.__SHUFFLE_MOBILE__ = ${config}; }"
    }

    /** Hands an already-loaded page a fresh token without a reload. */
    fun tokenUpdateScript(token: String): String {
        val quoted = JSONObject.quote(token)
        return "if (typeof window.shuffleMobileSetToken === 'function') { window.shuffleMobileSetToken($quoted); } " +
            "else if (window.__SHUFFLE_MOBILE__) { window.__SHUFFLE_MOBILE__.token = $quoted; }"
    }

    /** What to show when the worker answers the UI page with an HTTP error. */
    fun loadFailure(status: Int): String = if (status == 404)
        "This worker is too old to serve the phone UI. Update the worker, then try again."
    else "The worker could not open chat (HTTP $status). Try again in a moment."
}
