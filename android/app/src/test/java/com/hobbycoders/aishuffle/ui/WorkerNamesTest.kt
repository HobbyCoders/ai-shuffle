package com.hobbycoders.aishuffle.ui

import com.hobbycoders.aishuffle.model.Server
import com.hobbycoders.aishuffle.net.ApiClient
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test

/** What one worker's page is told about the others: enough to tell them apart, never where they are. */
class WorkerNamesTest {
    /** As AddServerActivity saves a direct pairing: under its address. */
    private fun paired(id: String, origin: String) = Server(id, java.net.URI(origin).host, origin, "aim_$id", "phone")
    private val open = paired("aaaa1111-0000", "https://open.example")
    private val home = paired("bbbb2222-0000", "https://192.0.2.7:8443")
    private val studio = paired("cccc3333-0000", "https://studio.example")
    private val all = listOf(open, home, studio)

    @Test fun anotherWorkersAddressNeverReachesThePage() {
        val names = WorkerNames.forPage(all, open.id) { null }
        for (worker in listOf(home, studio)) assertFalse(names.getValue(worker.id), names.getValue(worker.id).contains(worker.host.substringBefore(':')))
        assertEquals("Worker bbbb", names[home.id])
        assertNotEquals(names[home.id], names[studio.id])
        assertEquals("the same every time", names, WorkerNames.forPage(all.reversed(), open.id) { null })
        assertEquals("this page is at that address", "open.example", names[open.id])
    }

    @Test fun theNameAWorkerGivesItselfIsUsed() {
        val own = mapOf(home.id to "Living room", studio.id to "Studio PC", open.id to "Den")
        assertEquals(mapOf(open.id to "Den", home.id to "Living room", studio.id to "Studio PC"), WorkerNames.forPage(all, open.id, own::get))
    }

    @Test fun twoWithOneNameStayApart() {
        val names = WorkerNames.forPage(all, open.id) { if (it == open.id) null else "Shuffle" }
        assertEquals("Shuffle (bbbb2222)", names[home.id])
        assertEquals("Shuffle (cccc3333)", names[studio.id])
    }

    @Test fun anIdOrAnAddressIsNoName() {
        for (raw in listOf(null, "", "  ", "0123456789ab", "a".repeat(64), "123e4567-e89b-12d3-a456-426614174000", "192.0.2.7", "192.0.2.7:8443",
                "https://192.0.2.7", "2001:db8::7", "203.0.113.9")) assertNull(raw, WorkerNames.usable(raw, home))
        assertNull(WorkerNames.usable("studio.example", studio))
        assertEquals("only the machine's own part", "nas", WorkerNames.usable("nas.internal.example", studio))
        assertEquals("Studio PC", WorkerNames.usable(" Studio\u0000 PC ", studio))
    }

    @Test fun anAccountWorkerKeepsItsRegisteredNameUnlessThatIsAnId() {
        val shared = home.copy(accountId = "account", name = "Laptop")
        val container = studio.copy(accountId = "account", name = "0123456789ab")
        val names = WorkerNames.forPage(listOf(open, shared, container), open.id) { null }
        assertEquals("Laptop", names[shared.id])
        assertEquals("Worker cccc", names[container.id])
    }

    @Test fun aWorkersOwnNameIsReadFromItsOwnRowOnly() {
        assertEquals("Den", ApiClient.parseOwnName(JSONObject("""{"installs":[{"is_self":false,"device_name":"Other"},{"is_self":true,"device_name":"Den"}]}""")))
        assertNull(ApiClient.parseOwnName(JSONObject("""{"installs":[{"is_self":true,"device_name":null}]}""")))
        assertThrows(Exception::class.java) { ApiClient.parseOwnName(JSONObject("""{"installs":[{"device_name":"Other"}]}""")) }
    }

    @Test fun twoWorkersOnOneHostShowTheirPorts() {
        val first = paired("one", "https://studio.example"); val second = paired("two", "https://studio.example:8443")
        assertNull(WorkerRows.address(first))
        assertEquals("studio.example:8443", WorkerRows.address(second))
        assertEquals("studio.example:8443", WorkerRows.apart(second, listOf(first, second)))
        assertNull("alone, its name says it", WorkerRows.apart(second, listOf(second, home)))
        assertTrue(listOf(first, second).map { WorkerRows.apart(it, listOf(first, second)) }.toSet().size == 2)
    }
}
