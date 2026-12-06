package com.hobbycoders.aishuffle.ui

import org.junit.Assert.*
import org.junit.Test

class ChatLinkMenuTest {

    @Test fun scriptDataAppAndEmptyLinksAreNotOffered() {
        for (url in listOf(null, "", "javascript:alert(1)", "data:text/html,hi", "file:///sdcard/a.txt",
            "content://media/1", "intent://scan#Intent;end", "mailto:someone@example.com", "https://", "http:/example.com",
            "/relative/path", "https://example.com/" + "a".repeat(8192))) {
            assertNull(url, ChatLinkMenu.copyableLink(url))
        }
    }
}
