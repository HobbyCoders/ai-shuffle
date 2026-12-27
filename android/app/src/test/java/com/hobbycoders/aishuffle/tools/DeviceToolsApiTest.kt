package com.hobbycoders.aishuffle.tools

import com.hobbycoders.aishuffle.model.Server
import com.hobbycoders.aishuffle.net.ApiClient
import com.hobbycoders.aishuffle.net.ApiResult
import com.hobbycoders.aishuffle.net.DeviceKeyRenewal
import kotlinx.coroutines.runBlocking
import org.junit.Assert.*
import org.junit.Test

class DeviceToolsApiTest {
    @Test fun resultRejectionsRetainTheirHttpStatus() {
        for (status in listOf(400, 404, 405, 409, 410, 413, 422, 425, 429, 500)) {
            try {
                DeviceToolsApi.checkStatus("command/result", status)
                fail("HTTP $status must not be acknowledged")
            } catch (failure: ToolsHttpFailure) {
                assertEquals(status, failure.statusCode)
            }
        }
    }
    @Test fun missingEndpointsAndRevocationKeepTheirExistingMeaning() {
        for (path in listOf("pending", "capabilities")) {
            try { DeviceToolsApi.checkStatus(path, 404); fail("Unsupported worker") }
            catch (_: ToolsUnsupported) { }
        }
        for (status in listOf(401, 403)) {
            try { DeviceToolsApi.checkStatus("command/result", status); fail("Authorization revoked") }
            catch (_: ToolsAuthorizationRevoked) { }
        }
        DeviceToolsApi.checkStatus("command/result", 200)
    }
    @Test fun onlyAPickedWorkerIsAskedInTheOwnersName() = runBlocking {
        val server = Server("worker", "Worker", "https://worker.example", "aim_test", "phone")
        val keys = ApiClient::class.java.getDeclaredField("deviceKeys").apply { isAccessible = true }
        val before = keys.get(null)
        val calls = mutableListOf<String>()
        fun refuse(kind: String): ApiResult.Failure { calls += kind; return ApiResult.Failure("Reason for $kind", 403) }
        keys.set(null, DeviceKeyRenewal({ server }, { _, _ -> null }, { refuse("opening") }, inBackground = { refuse("background") }))
        try {
            for ((background, kind) in listOf(true to "background", false to "opening")) {
                try { DeviceToolsApi.request(server, "capabilities", background = background); fail("Refused") }
                catch (e: ToolsAuthorizationRevoked) { assertEquals("Reason for $kind", e.message) }
            }
            try { DeviceToolsApi.request(server, "pending"); fail("Refused") } catch (_: ToolsAuthorizationRevoked) { }
            assertEquals(listOf("background", "opening", "background"), calls)
        } finally { keys.set(null, before) }
    }
}
