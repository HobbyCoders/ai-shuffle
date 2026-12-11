package com.hobbycoders.aishuffle.ui

import org.junit.Assert.assertEquals
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

/** A tapped agent notification opens its chat scrolled to the post's card (#2261). */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [34])
class ChatPushFocusTest {
    @Test fun theFocusRidesOnlyWithAValidChat() {
        assertEquals("?session=chat-123&focus=post-1", ChatActivity.pushQuery("chat-123", "post-1"))
        assertEquals("?session=chat-123", ChatActivity.pushQuery("chat-123", null))
        assertEquals("?session=chat-123", ChatActivity.pushQuery("chat-123", "post-1&settings=x"))
        assertEquals("?session=chat-123", ChatActivity.pushQuery("chat-123", "../x"))
        assertEquals("", ChatActivity.pushQuery(null, "post-1"))
        assertEquals("", ChatActivity.pushQuery("chat?x=1", "post-1"))
    }

    @Test fun aFinishedTasksProgressCardIsTheFocus() {
        assertEquals("?session=chat-123&focus=task-progress:quotes-42",
            ChatActivity.pushQuery("chat-123", "task-progress:quotes-42"))
        // The chat keeps the session id rule: no colon there.
        assertEquals("", ChatActivity.pushQuery("task-progress:quotes-42", "post-1"))
    }
}
