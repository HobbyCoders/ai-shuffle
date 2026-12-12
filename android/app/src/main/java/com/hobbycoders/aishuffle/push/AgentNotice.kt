package com.hobbycoders.aishuffle.push

import com.hobbycoders.aishuffle.account.PairingInput
import com.hobbycoders.aishuffle.model.Server
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.suspendCancellableCoroutine
import kotlinx.coroutines.withTimeoutOrNull
import okhttp3.Call
import okhttp3.Callback
import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import org.json.JSONObject
import java.io.IOException
import java.util.concurrent.TimeUnit
import kotlin.coroutines.resume

/**
 * The text of an agent alert (#2261), read from the phone's own paired worker
 * when a needs-you push arrives. FCM still carries only ids: this text never
 * passes through the relay. It is shown only on the unlocked notification;
 * the lock screen gets [publicText], fixed words the phone chooses by [kind].
 */
internal data class AgentNotice(val title: String, val body: String, val focus: String, val kind: String) {
    companion object {
        const val TITLE_MAX = 80
        const val BODY_MAX = 200
        const val RAW_MAX = 8192
        val KINDS = setOf("post", "brief", "action")
        /** Bidi overrides and zero-width marks: a line must read as what it is. */
        private val UNSAFE = (0x200B..0x200F) + (0x202A..0x202E) + (0x2066..0x2069) + listOf(0xFEFF)
        /**
         * A post id, the card a tap opens: a task's progress line is
         * `task-progress:<task id>`, and task ids may hold `.` and `:`. Session
         * and worker ids keep [AttentionCommand.validId]. The server's
         * `agent_notification._POST_ID` and the web's `validPostId` match it.
         */
        private val POST_ID = Regex("[A-Za-z0-9_.:-]{1,200}")
        fun validFocus(value: String?) = value != null && POST_ID.matches(value)

        private fun line(value: Any?, max: Int): String? = (value as? String)?.takeIf { text ->
            text.isNotBlank() && text.length <= max && text.none { it.isISOControl() || it.code in UNSAFE }
        }

        /** Null for anything but a well-formed JSON answer: the fixed text is shown instead. */
        fun parse(code: Int, contentType: String?, raw: String): AgentNotice? {
            if (code != 200 || raw.toByteArray(Charsets.UTF_8).size > RAW_MAX) return null
            if (contentType?.substringBefore(';')?.trim()?.equals("application/json", true) != true) return null
            val json = runCatching { JSONObject(raw) }.getOrNull() ?: return null
            val title = line(json.opt("title"), TITLE_MAX) ?: return null
            val body = line(json.opt("body"), BODY_MAX) ?: return null
            val focus = (json.opt("focus") as? String)?.takeIf { validFocus(it) } ?: return null
            val kind = (json.opt("kind") as? String)?.takeIf { it in KINDS } ?: return null
            return AgentNotice(title, body, focus, kind)
        }

        /** The lock-screen line: never a name, a subject or mail text. */
        fun publicText(kind: String?): String = when (kind) {
            "action" -> "Something is waiting for your OK"
            "brief" -> "Your morning brief is ready"
            "post" -> "Your agent posted an update"
            else -> NeedsYouNotifications.FIXED_TEXT
        }
    }
}

/** Asks the bound worker for an alert's text, for at most [TIMEOUT_MS]. */
internal object AgentNoticeFetcher {
    const val TIMEOUT_MS = 5_000L
    const val PATH = "api/v1/owner/agent/notification"

    private val client: OkHttpClient by lazy {
        OkHttpClient.Builder()
            .connectTimeout(TIMEOUT_MS, TimeUnit.MILLISECONDS).readTimeout(TIMEOUT_MS, TimeUnit.MILLISECONDS)
            .callTimeout(TIMEOUT_MS, TimeUnit.MILLISECONDS)
            .followRedirects(false).followSslRedirects(false).build()
    }

    /** Only the two ids the push carried, to the paired HTTPS origin, with this phone's own key. */
    fun request(server: Server, command: AttentionCommand): Request {
        val origin = PairingInput.origin(server.baseUrl)
        require(origin == server.baseUrl && AttentionCommand.validId(command.session))
        val url = origin.toHttpUrl().newBuilder().addPathSegments(PATH)
            .addQueryParameter("session_id", command.session)
            .addQueryParameter("version", command.version.toString()).build()
        return Request.Builder().url(url)
            .header("Authorization", "Bearer ${server.apiKey}")
            .header("Accept", "application/json").header("Cache-Control", "no-store")
            .apply {
                if (server.hasCfAccess) {
                    header("CF-Access-Client-Id", server.cfAccessClientId!!)
                    header("CF-Access-Client-Secret", server.cfAccessClientSecret!!)
                }
            }
            .get().build()
    }

    /**
     * Blocking, at most [timeoutMs]. Null whenever the text cannot be had (a
     * clear, an unreachable worker, a refusal, a slow or malformed answer), so
     * the caller shows today's fixed text. Uses the saved key as it is: a key
     * renewal could take far longer than a notification may wait.
     */
    fun fetch(server: Server, command: AttentionCommand, timeoutMs: Long = TIMEOUT_MS,
              call: suspend (Request) -> AgentNotice? = { execute(it) }): AgentNotice? {
        if (command.action == "clear") return null
        return runCatching {
            val request = request(server, command)
            runBlocking { withTimeoutOrNull(timeoutMs) { call(request) } }
        }.getOrNull()
    }

    /** Cancelled with its coroutine, so a timeout really ends the request. */
    internal suspend fun execute(request: Request): AgentNotice? = suspendCancellableCoroutine { continuation ->
        val call = client.newCall(request)
        continuation.invokeOnCancellation { call.cancel() }
        call.enqueue(object : Callback {
            override fun onFailure(call: Call, e: IOException) { continuation.resume(null) }
            override fun onResponse(call: Call, response: Response) {
                continuation.resume(runCatching { response.use { read(it) } }.getOrNull())
            }
        })
    }

    private fun read(response: Response): AgentNotice? {
        val source = response.body?.source() ?: return null
        source.request(RAW_LIMIT)
        if (source.buffer.size > AgentNotice.RAW_MAX) return null
        return AgentNotice.parse(response.code, response.header("Content-Type"), source.buffer.readUtf8())
    }

    private const val RAW_LIMIT = AgentNotice.RAW_MAX + 1L
}
