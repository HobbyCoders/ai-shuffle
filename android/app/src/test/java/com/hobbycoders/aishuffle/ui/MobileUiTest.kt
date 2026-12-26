package com.hobbycoders.aishuffle.ui

import com.hobbycoders.aishuffle.model.Server
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class MobileUiTest {
    @Test fun theWorkerServesThePhoneUiAtMobile() {
        assertEquals("https://worker.example/mobile/", MobileUi.indexUrl("https://Worker.Example/"))
        assertEquals("https://worker.example:8443/mobile/", MobileUi.indexUrl("https://worker.example:8443"))
    }

    @Test fun onlyThePairedWorkersPhoneUiCounts() {
        val base = "https://worker.example"
        for (url in listOf("https://worker.example/mobile/", "https://worker.example/mobile", "https://worker.example/mobile/chat/abc?x=1",
                "https://worker.example:443/mobile/_app/immutable/entry/start.js")) assertTrue(url, MobileUi.isUiUrl(base, url))
        for (url in listOf("https://worker.example/", "https://worker.example/chat", "https://worker.example/mobilex",
                "https://worker.example/api/v1/auth/status", "https://worker.example/mobile/../api/v1/x",
                "https://worker.example/mobile/%2E%2E/api", "http://worker.example/mobile/", "https://worker.example:8443/mobile/",
                "https://worker.example.evil/mobile/", "https://user@worker.example/mobile/",
                "https://appassets.androidplatform.net/assets/mobile-ui/", "about:blank", null)) assertFalse(url.toString(), MobileUi.isUiUrl(base, url))
    }

    @Test fun bootstrapScriptCarriesTheRuntimeContractAsJson() {
        val script = MobileUi.bootstrapScript("https://Worker.Example:8443/", "shc_abc\"</script>", " 0.8.6 ", "Pixel 9", false)
        // Only the top-level phone UI page receives the session.
        assertTrue(script.startsWith("if (window.top === window && location.pathname.indexOf(\"/mobile/\") === 0) { window.__SHUFFLE_MOBILE__ = {"))
        assertTrue(script.endsWith("}; }"))
        val json = runtime(script)
        assertEquals("https://worker.example:8443", json.getString("apiOrigin"))
        assertEquals("shc_abc\"</script>", json.getString("token"))
        assertEquals("0.8.6", json.getString("version"))
        assertEquals("Pixel 9", json.getString("deviceName"))
        assertFalse(json.getBoolean("sendCookies"))
        // The raw closing tag never appears: org.json escapes the slash.
        assertFalse(script.contains("</script>"))
        val native = json.getJSONObject("native")
        assertEquals("android", native.getString("platform"))
        assertEquals(MobileUi.BRIDGE_VERSION, native.getInt("bridge"))
        assertEquals(MobileUi.CAPABILITIES, (0 until native.getJSONArray("capabilities").length()).map { native.getJSONArray("capabilities").getString(it) })
    }

    @Test fun capabilitiesTheDeviceLacksAreNotAdvertised() {
        val json = runtime(MobileUi.bootstrapScript("https://worker.example", "shc_x", null, null, false, listOf("microphone")))
        assertEquals(1, json.getJSONObject("native").getJSONArray("capabilities").length())
    }

    private fun runtime(script: String) =
        JSONObject(script.substringAfter("window.__SHUFFLE_MOBILE__ = ").removeSuffix(" }").removeSuffix(";"))

    @Test fun voiceRoutingMessagesRequireBooleanCallState() {
        assertTrue(MobileUi.CAPABILITIES.contains("voice-routing"))
        assertEquals(MobileUi.ShellMessage.VoiceCall(true), MobileUi.shellMessage("{\"type\":\"voice-call\",\"active\":true}"))
        assertEquals(MobileUi.ShellMessage.VoiceCall(false), MobileUi.shellMessage("{\"type\":\"voice-call\",\"active\":false}"))
        assertNull(MobileUi.shellMessage("{\"type\":\"voice-call\",\"active\":\"true\"}"))
        assertNull(MobileUi.shellMessage("{\"type\":\"voice-call\"}"))
    }

    @Test fun voiceCallStateIsParsedStrictlyAndTitlesAreBounded() {
        assertTrue(MobileUi.CAPABILITIES.contains(MobileUi.VOICE_CALL_CONTROLS))
        assertEquals(MobileUi.ShellMessage.VoiceCallState("live", true, 1700000000000, "Planning"),
            MobileUi.shellMessage("{\"type\":\"voice-call-state\",\"status\":\"live\",\"muted\":true,\"since\":1700000000000,\"title\":\" Planning\\n\"}"))
        assertEquals(MobileUi.ShellMessage.VoiceCallState("connecting", false, null, null),
            MobileUi.shellMessage("{\"type\":\"voice-call-state\",\"status\":\"connecting\",\"muted\":false,\"since\":-1,\"title\":\"  \"}"))
        val long = MobileUi.shellMessage("{\"type\":\"voice-call-state\",\"status\":\"live\",\"muted\":false,\"title\":\"" + "x".repeat(100) + "\"}")
        assertEquals(MobileUi.MAX_CALL_TITLE, (long as MobileUi.ShellMessage.VoiceCallState).title!!.length)
        for (raw in listOf("{\"type\":\"voice-call-state\",\"status\":\"ended\",\"muted\":false}",
                "{\"type\":\"voice-call-state\",\"status\":\"live\"}",
                "{\"type\":\"voice-call-state\",\"status\":\"live\",\"muted\":\"false\"}",
                "{\"type\":\"voice-call-state\",\"muted\":true}")) assertNull(raw, MobileUi.shellMessage(raw))
    }

    @Test fun voiceCallCommandsDispatchAQuotedPageEvent() {
        assertEquals("window.dispatchEvent(new CustomEvent('shufflevoicecall', { detail: { command: \"hangup\" } }))",
            MobileUi.voiceCallEventScript(MobileUi.VoiceCallCommand.HANGUP))
        assertTrue(MobileUi.voiceCallEventScript(MobileUi.VoiceCallCommand.NOTIFICATIONS_OFF).contains("\"notifications-off\""))
    }

    @Test fun shellMessagesAreParsedStrictly() {
        assertEquals(MobileUi.ShellMessage.WorkerBar(true), MobileUi.shellMessage("{\"type\":\"worker-bar\",\"shown\":true}"))
        assertEquals(MobileUi.ShellMessage.WorkerBar(false), MobileUi.shellMessage("{\"type\":\"worker-bar\",\"shown\":false}"))
        assertEquals(MobileUi.ShellMessage.OpenWorkers, MobileUi.shellMessage("{\"type\":\"workers\"}"))
        assertEquals(MobileUi.ShellMessage.OpenAppSettings(PhoneSection.TOP), MobileUi.shellMessage("{\"type\":\"app-settings\"}"))
        assertTrue("the page shows App settings only to an app that answers it", MobileUi.APP_SETTINGS in MobileUi.CAPABILITIES)
        for (raw in listOf(null, "", "not json", "[]", "{}", "{\"type\":\"worker-bar\"}", "{\"type\":\"worker-bar\",\"shown\":\"true\"}",
                "{\"type\":\"worker-bar\",\"shown\":1}", "{\"type\":\"connect\",\"url\":\"https://evil.example\"}",
                "{\"type\":\"workers\",\"pad\":\"" + "x".repeat(300) + "\"}")) assertNull(raw.toString(), MobileUi.shellMessage(raw))
    }

    @Test fun theWorkerListMessagesAreParsedStrictly() {
        assertEquals("worker-list", MobileUi.WORKER_LIST)
        assertTrue(MobileUi.WORKER_LIST in MobileUi.CAPABILITIES)
        assertEquals(MobileUi.ShellMessage.UiReady, MobileUi.shellMessage("{\"type\":\"ui-ready\"}"))
        assertEquals(MobileUi.ShellMessage.WorkerList, MobileUi.shellMessage("{\"type\":\"worker-list\"}"))
        assertEquals(MobileUi.ShellMessage.AddWorker, MobileUi.shellMessage("{\"type\":\"add-worker\"}"))
        assertEquals(MobileUi.ShellMessage.Connect("studio"), MobileUi.shellMessage("{\"type\":\"connect\",\"worker\":\"studio\"}"))
        for (raw in listOf("{\"type\":\"connect\"}", "{\"type\":\"connect\",\"worker\":\"\"}", "{\"type\":\"connect\",\"worker\":7}",
                "{\"type\":\"connect\",\"worker\":null}", "{\"type\":\"connect\",\"worker\":{\"id\":\"studio\"}}",
                "{\"type\":\"connect\",\"worker\":\"" + "x".repeat(200) + "\"}")) assertNull(raw, MobileUi.shellMessage(raw))
    }

    @Test fun appSettingsOpensAKnownSectionAndOtherwiseTheTop() {
        for ((wire, section) in listOf("account" to PhoneSection.ACCOUNT, "workers" to PhoneSection.WORKERS, "tools" to PhoneSection.TOOLS))
            assertEquals(MobileUi.ShellMessage.OpenAppSettings(section), MobileUi.shellMessage("{\"type\":\"app-settings\",\"section\":\"$wire\"}"))
        for (value in listOf("\"sign-out\"", "\"\"", "\"TOOLS\"", "3", "null", "[\"tools\"]"))
            assertEquals(value, MobileUi.ShellMessage.OpenAppSettings(PhoneSection.TOP),
                MobileUi.shellMessage("{\"type\":\"app-settings\",\"section\":$value}"))
    }

    @Test fun theWorkerListCarriesNoCredentialAndNoDirectAddress() {
        // As AddServerActivity saves it: the name of a direct pairing is its address.
        val direct = Server.create(java.net.URI("https://studio.example").host, "https://studio.example", "aim_secret").copy(deviceId = "device-secret")
        val shared = direct.copy(id = "shared", name = "Laptop", baseUrl = "https://laptop.example:8443", accountId = "account-secret",
            hubUrl = "https://hub.example", hubServerId = "hub-secret", cfAccessClientId = "cf-id", cfAccessClientSecret = "cf-secret")
        val pending = shared.copy(id = "new", apiKey = "")
        val names = WorkerNames.forPage(listOf(shared, direct, pending), shared.id) { null }
        val script = MobileUi.workersEventScript(listOf(
            MobileUi.ListedWorker.of(shared, names.getValue(shared.id), online = true, current = true),
            MobileUi.ListedWorker.of(direct, names.getValue(direct.id), online = null, current = false),
            MobileUi.ListedWorker.of(pending, names.getValue(pending.id), online = false, current = false)))
        for (private in listOf("secret", "cf-id", "hub.example", "studio.example")) assertFalse(private, script.contains(private))
        val workers = detail(script, "shuffleworkers").getJSONArray("workers")
        assertEquals(setOf("id", "name", "online", "current", "authorized", "origin"), workers.getJSONObject(0).keys().asSequence().toSet())
        assertEquals("https://laptop.example:8443", workers.getJSONObject(0).getString("origin"))
        assertTrue(workers.getJSONObject(0).getBoolean("current") && workers.getJSONObject(0).getBoolean("online"))
        assertTrue(workers.getJSONObject(1).isNull("origin") && workers.getJSONObject(1).isNull("online"))
        assertTrue(workers.getJSONObject(1).getBoolean("authorized"))
        assertFalse(workers.getJSONObject(2).getBoolean("authorized") || workers.getJSONObject(2).getBoolean("online"))
    }

    @Test fun pageEventsAreEscapedAsJavaScript() {
        val name = "a'\"\\</script>\u2028\u2029`\${1}"
        val script = MobileUi.connectEventScript("id", name)
        assertFalse(script.contains('\u2028') || script.contains('\u2029') || script.contains("</script>"))
        val refused = detail(script, "shuffleconnect")
        assertEquals(name, refused.getString("message"))
        assertEquals("refused", refused.getString("state"))
        val connecting = detail(MobileUi.connectEventScript("id", null), "shuffleconnect")
        assertEquals("connecting", connecting.getString("state"))
        assertFalse(connecting.has("message"))
    }

    @Test fun aChatOpensInThePageAsItStands() {
        assertEquals("chat-1", detail(MobileUi.openSessionScript("chat-1"), "open-session").getString("sessionId"))
        assertEquals("task-progress:t.1", detail(MobileUi.openSessionScript("chat-1", "task-progress:t.1"), "open-session").getString("focus"))
        assertFalse(detail(MobileUi.openSessionScript("chat-1", "<post>"), "open-session").has("focus"))
    }

    private fun detail(script: String, event: String): JSONObject {
        val start = "window.dispatchEvent(new CustomEvent(\"$event\", { detail: "
        assertTrue(script, script.startsWith(start) && script.endsWith(" }))"))
        return JSONObject(script.removePrefix(start).removeSuffix(" }))"))
    }

    @Test fun tokenUpdateQuotesTheToken() {
        val script = MobileUi.tokenUpdateScript("shc_'quoted'\\")
        assertTrue(script.contains("window.shuffleMobileSetToken(\"shc_'quoted'\\\\\")"))
        assertTrue(script.contains("window.__SHUFFLE_MOBILE__.token = \"shc_'quoted'\\\\\""))
    }
}
