package com.hobbycoders.aishuffle

import android.app.NotificationManager
import android.content.Intent
import android.view.View
import android.view.ViewGroup
import android.webkit.WebResourceResponse
import android.webkit.WebView
import androidx.lifecycle.Lifecycle
import androidx.test.core.app.ActivityScenario
import androidx.test.core.app.ApplicationProvider
import androidx.test.espresso.action.ViewActions.click
import androidx.test.espresso.assertion.ViewAssertions.matches
import androidx.test.espresso.matcher.ViewMatchers.isDisplayed
import androidx.test.espresso.matcher.ViewMatchers.withText
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import androidx.test.runner.lifecycle.ActivityLifecycleMonitorRegistry
import androidx.test.runner.lifecycle.Stage
import com.hobbycoders.aishuffle.account.AccountRepository
import com.hobbycoders.aishuffle.account.AccountSession
import com.hobbycoders.aishuffle.account.AccountStore
import com.hobbycoders.aishuffle.data.ServerStore
import com.hobbycoders.aishuffle.model.Server
import com.hobbycoders.aishuffle.net.ApiClient
import com.hobbycoders.aishuffle.push.AgentNotice
import com.hobbycoders.aishuffle.push.AttentionCommand
import com.hobbycoders.aishuffle.push.NeedsYouNotifications
import com.hobbycoders.aishuffle.tools.DeviceToolsRuntime
import com.hobbycoders.aishuffle.tools.ToolsPreferences
import com.hobbycoders.aishuffle.ui.ChatActivity
import com.hobbycoders.aishuffle.ui.ConnectActivity
import com.hobbycoders.aishuffle.ui.MobileUi
import com.hobbycoders.aishuffle.ui.ShellNavigation
import com.hobbycoders.aishuffle.ui.ThisPhoneActivity
import com.hobbycoders.aishuffle.ui.VoiceCallService
import com.hobbycoders.aishuffle.ui.VoiceCallKeeper
import kotlinx.coroutines.MainScope
import kotlinx.coroutines.launch
import kotlinx.coroutines.runBlocking
import okhttp3.OkHttpClient
import org.json.JSONObject
import org.junit.After
import org.junit.Assert.*
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import java.io.ByteArrayInputStream
import java.time.Instant
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicReference

/** Who may have a chat open, and what chat does when its worker, its page or its right to be open goes. */
@RunWith(AndroidJUnit4::class)
class WorkerAccessSmokeTest {
    private val context get() = ApplicationProvider.getApplicationContext<android.content.Context>()
    private val instrumentation get() = InstrumentationRegistry.getInstrumentation()
    private val studio = Server.create("Studio", "https://studio-fixture.example", "aim_studio_fixture")
    private val laptop = Server.create("Laptop", "https://laptop-fixture.example", "aim_laptop_fixture")
    private val apiField = ApiClient::class.java.getDeclaredField("client\$delegate").apply { isAccessible = true }
    private var oldApi: Any? = null
    private lateinit var presence: PresenceFixture
    private val sessions = AtomicInteger()
    /** Holds every request for a session, as a worker whose address swallows connections. */
    private val held = CountDownLatch(1)
    @Volatile private var hold = false
    /** Null: the worker's gateway answers 503. */
    @Volatile private var page: String? = PAGE

    private fun waitFor(message: String, seconds: Long = 15, condition: () -> Boolean) = runBlocking {
        try { kotlinx.coroutines.withTimeout(seconds * 1_000) { while (!condition()) kotlinx.coroutines.delay(50) } }
        catch (error: kotlinx.coroutines.TimeoutCancellationException) { throw AssertionError(message, error) }
    }
    private fun web(view: View): WebView? = view as? WebView ?:
        (view as? ViewGroup)?.let { group -> (0 until group.childCount).firstNotNullOfOrNull { web(group.getChildAt(it)) } }
    private fun evaluate(activity: ChatActivity, code: String): String {
        val value = AtomicReference(""); val done = CountDownLatch(1)
        instrumentation.runOnMainSync { web(activity.window.decorView)?.evaluateJavascript(code) { value.set(it); done.countDown() } ?: done.countDown() }
        done.await(3, TimeUnit.SECONDS)
        return value.get()
    }
    private fun call(activity: ChatActivity) = ChatActivity::class.java.getDeclaredField("voiceCall").apply { isAccessible = true }.get(activity) as VoiceCallKeeper
    private fun covered(activity: ChatActivity): Boolean {
        var showing = true
        instrumentation.runOnMainSync {
            val surface = ChatActivity::class.java.getDeclaredField("surface").apply { isAccessible = true }.get(activity) as View
            showing = surface.visibility == View.VISIBLE
        }
        return showing
    }
    private fun resumed(screen: Class<*>): Boolean {
        var found = false
        instrumentation.runOnMainSync { found = ActivityLifecycleMonitorRegistry.getInstance().getActivitiesInStage(Stage.RESUMED).any(screen::isInstance) }
        return found
    }
    private fun chat(vararg extras: Pair<String, String>, picked: Boolean = false) = Intent(context, ChatActivity::class.java)
        .putExtra(ChatActivity.EXTRA_SERVER_ID, studio.id).putExtra(ChatActivity.EXTRA_PICKED, picked)
        .apply { extras.forEach { (name, value) -> putExtra(name, value) } }
    private fun ActivityScenario<ChatActivity>.activity(): ChatActivity { lateinit var it: ChatActivity; onActivity { a -> it = a }; return it }
    private fun shown(activity: ChatActivity) = waitFor("Chat did not show") { !covered(activity) && evaluate(activity, "!!document.querySelector('h1')") == "true" }

    @Before fun fixture() {
        instrumentation.runOnMainSync {
            DeviceToolsRuntime.stop(); ToolsPreferences(context).setEnabled(false); AccountStore(context).clear()
            ServerStore.get(context).apply { getAll().forEach { remove(it.id) }; add(studio); selectedToolsServerId = null }
        }
        oldApi = apiField.get(null)
        apiField.set(null, lazyOf(OkHttpClient.Builder().addInterceptor { chain ->
            val request = chain.request()
            val server = listOf(studio, laptop).single { it.host == request.url.host }
            when (request.url.encodedPath) {
                PresenceFixture.DIRECTORY -> PresenceFixture.directory(request, "0123456789ab")
                "/api/v1/mobile/key/renew" -> { if (hold) held.await(60, TimeUnit.SECONDS); PresenceFixture.renewDeviceKey(request, server) }
                "/api/v1/mobile/web-session/reservations" -> PresenceFixture.response(request, 200, JSONObject()
                    .put("reservation", "wsm_" + "a".repeat(43)).put("expires_at", "2099-01-01T00:00:00Z").put("expires_in", 120).toString())
                "/api/v1/mobile/web-session" -> { sessions.incrementAndGet(); PresenceFixture.response(request, 200, "{\"session_token\":\"fixture-session\"}") }
                else -> PresenceFixture.response(request, 404, "{}")
            }.newBuilder().header("Content-Type", "application/json").header("Cache-Control", "no-store").build()
        }.build()))
        presence = PresenceFixture(validatedNetwork = true) { if (hold) throw java.net.SocketTimeoutException("held") else PresenceFixture.response(it, 503, "{}") }
        ChatActivity.uiFixture = { request -> html(if (request.url.path?.startsWith(MobileUi.PATH) == true && '.' in request.url.lastPathSegment.orEmpty()) null else page) }
    }
    private fun html(body: String?) = WebResourceResponse("text/html", "utf-8", if (body == null) 503 else 200, "Fixture", emptyMap(),
        ByteArrayInputStream(body.orEmpty().toByteArray()))
    @After fun restore() {
        held.countDown()
        ChatActivity.uiFixture = null; presence.close(); apiField.set(null, oldApi)
        context.getSystemService(NotificationManager::class.java).cancelAll()
        context.getSharedPreferences("needs_you_push", 0).edit().clear().commit()
        instrumentation.runOnMainSync {
            ActivityLifecycleMonitorRegistry.getInstance().let { all -> Stage.values().filter { it != Stage.DESTROYED }.flatMap(all::getActivitiesInStage) }.forEach { it.finish() }
            DeviceToolsRuntime.stop(); AccountStore(context).clear()
            ServerStore.get(context).apply { getAll().forEach { remove(it.id) } }
        }
    }

    @Test fun signingOutTakesThePreviousAccountsNotificationsWithIt() {
        val account = AccountSession("https://hub-fixture.example", "fixture-token", Instant.now().plusSeconds(3600).toString(),
            "fixture-phone", "fixture-account", "fixture-user", true)
        val shared = laptop.copy(accountId = account.accountId, hubUrl = account.hub, hubServerId = "laptop", deviceId = account.deviceId)
        AccountStore(context).save(account); ServerStore.get(context).add(shared)
        val manager = context.getSystemService(NotificationManager::class.java)
        for ((worker, server) in listOf("dev_shared" to shared, "dev_direct" to studio)) {
            NeedsYouNotifications.bind(context, worker, server)
            NeedsYouNotifications.display(context, AttentionCommand(worker, "chat-$worker", 1, "one", "alert", "A chat needs you",
                System.currentTimeMillis() / 1000 + 600, true), server)
        }
        waitFor("Both notifications") { manager.activeNotifications.size == 2 }
        MainScope().launch { AccountRepository(context).clearLocal(forgetInstall = true) }
        waitFor("The signed-out account's notification stayed") { manager.activeNotifications.map { it.tag } == listOf("needs-you:chat-dev_direct") }
    }

    @Test fun removingAWorkerEndsItsHiddenChatAndCallAtOnce() {
        ActivityScenario.launch<ChatActivity>(chat()).use { scenario ->
            val activity = scenario.activity(); shown(activity)
            instrumentation.runOnMainSync { activity.handleShellMessage(MobileUi.ShellMessage.VoiceCall(true)) }
            assertTrue(call(activity).active)
            scenario.moveToState(Lifecycle.State.CREATED)
            assertFalse("another page is in front, and chat stays under it", activity.isFinishing)
            MainScope().launch { AccountRepository(context).remove(studio) }
            waitFor("The removed worker's chat stayed open", seconds = 3) { activity.isFinishing }
            assertFalse(call(activity).active)
        }
    }

    @Test fun aNotificationForTheWorkerOnACallOpensInThatPage() {
        NeedsYouNotifications.bind(context, "dev_studio", studio)
        ActivityScenario.launch<ChatActivity>(chat()).use { scenario ->
            val activity = scenario.activity(); shown(activity)
            instrumentation.runOnMainSync { activity.handleShellMessage(MobileUi.ShellMessage.VoiceCall(true)) }
            val before = sessions.get()
            instrumentation.runOnMainSync { activity.startActivity(chat("push_worker_id" to "dev_studio", "push_session_id" to "chat-9")) }
            waitFor("The page was not told which chat") { evaluate(activity, "window.openedChat || ''") == "\"chat-9\"" }
            waitFor("The call's own chat is in front") { activity.lifecycle.currentState == Lifecycle.State.RESUMED }
            assertTrue("the call goes on", call(activity).active)
            assertEquals("a second session would end the first one", before, sessions.get())
            instrumentation.runOnMainSync { activity.handleShellMessage(MobileUi.ShellMessage.VoiceCall(false)) }
        }
    }

    @Test fun pickingTheWorkerOnACallAgainReturnsToThatPage() {
        ServerStore.get(context).add(laptop)
        ActivityScenario.launch<ChatActivity>(chat()).use { scenario ->
            val activity = scenario.activity(); shown(activity)
            instrumentation.runOnMainSync { activity.handleShellMessage(MobileUi.ShellMessage.VoiceCall(true)) }
            // Another worker's notification opens its chat above the call.
            instrumentation.runOnMainSync { activity.startActivity(chat().putExtra(ChatActivity.EXTRA_SERVER_ID, laptop.id)) }
            waitFor("The other worker's chat did not open") { activity.lifecycle.currentState == Lifecycle.State.CREATED && resumed(ChatActivity::class.java) && sessions.get() == 2 }
            waitFor("The other worker's page did not load") { recent().first() == laptop.id }
            instrumentation.runOnMainSync {
                val other = front<ChatActivity>(); val page = web(other.window.decorView)!!
                ShellNavigation.switchChat(other, studio, picked = true)
                assertTrue(other.isFinishing)
                page.webViewClient.onPageFinished(page, page.url!!) // its load ends only now
            }
            waitFor("The call's own chat is in front") { activity.lifecycle.currentState == Lifecycle.State.RESUMED }
            assertEquals("the closing chat is not the one used last", studio.id, recent().first())
            assertTrue("the call goes on", call(activity).active)
            assertEquals("a second session would end the first one", 2, sessions.get())
            instrumentation.runOnMainSync { activity.handleShellMessage(MobileUi.ShellMessage.VoiceCall(false)) }
        }
    }

    /** Chat as the app itself opens it: at the root of the task. */
    private fun onCall(): ChatActivity {
        context.startActivity(ShellNavigation.chat(context, studio, picked = false))
        val activity = awaitScreen(ChatActivity::class.java); shown(activity)
        instrumentation.runOnMainSync { activity.handleShellMessage(MobileUi.ShellMessage.VoiceCall(true)) }
        return activity
    }
    private fun returned(activity: ChatActivity, sessionsBefore: Int) {
        waitFor("The call's own chat is in front") { activity.lifecycle.currentState == Lifecycle.State.RESUMED }
        Thread.sleep(500)
        assertEquals("nothing was put over it", Lifecycle.State.RESUMED, activity.lifecycle.currentState)
        assertTrue("the call goes on", call(activity).active)
        assertEquals("a second session would end the first one", sessionsBefore, sessions.get())
    }
    private fun recent() = ServerStore.get(context).run { orderedByRecentUse(getAll()) }.map { it.id }
    private inline fun <reified A : android.app.Activity> front(): A =
        ActivityLifecycleMonitorRegistry.getInstance().getActivitiesInStage(Stage.RESUMED).filterIsInstance<A>().single()
    private fun tapRow(activity: android.app.Activity, words: String) = instrumentation.runOnMainSync {
        find(activity.window.decorView) { it.hasOnClickListeners() && find(it) { t -> (t as? android.widget.TextView)?.text?.toString() == words } != null }!!.performClick()
    }

    @Test fun theNativePickersReturnToTheCallInsteadOfReplacingIt() {
        val activity = onCall()
        instrumentation.runOnMainSync { activity.startActivity(ShellNavigation.thisPhone(activity)) }
        tapRow(awaitScreen(ThisPhoneActivity::class.java), "Studio")
        onDialogView(withText("Open chat")).perform(click())
        returned(activity, 1)
        instrumentation.runOnMainSync { activity.startActivity(ConnectActivity.intent(activity)) }
        tapRow(awaitScreen(ConnectActivity::class.java), "Studio")
        returned(activity, 1)
    }

    @Test fun theCallNotificationReturnsToTheCallFromUnderAnotherWorkersChat() {
        ServerStore.get(context).add(laptop)
        val activity = onCall()
        instrumentation.runOnMainSync { activity.startActivity(chat().putExtra(ChatActivity.EXTRA_SERVER_ID, laptop.id)) }
        waitFor("The other worker's chat did not open") { activity.lifecycle.currentState == Lifecycle.State.CREATED && resumed(ChatActivity::class.java) && sessions.get() == 2 }
        waitFor("The other worker's page did not load") { recent().first() == laptop.id }
        val tap = VoiceCallService.notification(context, VoiceCallService.Call(studio.id, "Studio")).contentIntent
        tap.send(); returned(activity, 2)
        assertEquals("the next launch opens the worker they came back to", listOf(studio.id, laptop.id), recent())
        tap.send(); returned(activity, 2)
    }

    @Test fun aPostNotificationDuringACallNamesItsPostToThatPage() {
        NeedsYouNotifications.bind(context, "dev_studio", studio)
        val activity = onCall()
        val manager = context.getSystemService(NotificationManager::class.java)
        NeedsYouNotifications.display(context, AttentionCommand("dev_studio", "chat-9", 1, "one", "alert", "A chat needs you",
            System.currentTimeMillis() / 1000 + 600, true), studio, AgentNotice("Agent", "Done", "task-progress:t.1", "post"))
        waitFor("The notification") { manager.activeNotifications.any { it.tag == "needs-you:chat-9" } }
        manager.activeNotifications.single { it.tag == "needs-you:chat-9" }.notification.contentIntent.send()
        waitFor("The page was not told which post") { evaluate(activity, "window.openedChat + ' ' + window.openedPost") == "\"chat-9 task-progress:t.1\"" }
        returned(activity, 1)
    }

    @Test fun aPageThatLoadsItselfAgainIsCheckedLikeTheFirstButNotCovered() {
        ActivityScenario.launch<ChatActivity>(chat()).use { scenario ->
            val activity = scenario.activity(); shown(activity)
            val reveal = ChatActivity::class.java.getDeclaredField("reveal").apply { isAccessible = true }.get(activity)
            fun pending() = reveal.javaClass.getDeclaredMethod("getPending").invoke(reveal) as Boolean
            evaluate(activity, "history.pushState({}, '', '/mobile/?session=x'); location.hash = 'y'")
            Thread.sleep(500)
            assertFalse("a move inside the page is not a new page", pending())
            evaluate(activity, "window.before = true; location.reload()")
            waitFor("The page did not load again") { assertFalse("an ordinary reload is not covered", covered(activity)); evaluate(activity, "!window.before && !!document.querySelector('h1')") == "true" }
            waitFor("Its first screen was not noticed") { assertFalse("an ordinary reload is not covered", covered(activity)); !pending() }
            page = EMPTY
            evaluate(activity, "location.reload()")
            waitFor("The empty page was left on screen") { text(activity, "Studio didn’t open") }
            page = PAGE
            tapRow(activity, "Try again")
            shown(activity)
        }
    }

    @Test fun aPageThatNeverDrawsEndsOnTryAgainAndLoadsAfresh() {
        page = EMPTY
        ActivityScenario.launch<ChatActivity>(chat()).use { scenario ->
            val activity = scenario.activity()
            waitFor("An empty page was shown as chat") { text(activity, "Studio didn’t open") }
            assertTrue(covered(activity))
            page = PAGE
            instrumentation.runOnMainSync { find(activity.window.decorView) { (it as? android.widget.TextView)?.text?.toString() == "Try again" }!!.performClick() }
            shown(activity)
        }
    }

    @Test fun aPageThatDrawsAfterAllIsCheckedAgainWhenItReloads() {
        page = EMPTY
        ActivityScenario.launch<ChatActivity>(chat()).use { scenario ->
            val activity = scenario.activity()
            waitFor("An empty page was shown as chat") { text(activity, "Studio didn’t open") }
            evaluate(activity, "document.body.innerHTML = '<h1>Late</h1>'")
            instrumentation.runOnMainSync { activity.handleShellMessage(MobileUi.ShellMessage.UiReady) }
            shown(activity)
            evaluate(activity, "location.reload()")
            waitFor("The empty page was left on screen") { covered(activity) && text(activity, "Studio didn’t open") }
        }
    }

    @Test fun anOlderPageThatRenderedButNeverReportsIsStillShown() {
        page = "<!doctype html><html><body><p>Older worker page</p></body></html>"
        ActivityScenario.launch<ChatActivity>(chat()).use { scenario ->
            val activity = scenario.activity()
            waitFor("The older page stayed covered") { !covered(activity) }
            assertTrue(evaluate(activity, "document.body.innerText").contains("Older worker page"))
        }
    }

    @Test fun aWorkerPickedByHandIsTriedAgainOnReturnAndStillOpensTheTappedChat() {
        NeedsYouNotifications.bind(context, "dev_studio", studio)
        ServerStore.get(context).add(laptop)
        page = null
        ActivityScenario.launch<ChatActivity>(chat("push_worker_id" to "dev_studio", "push_session_id" to "chat-9", picked = true)).use { scenario ->
            val activity = scenario.activity()
            waitFor("The failed load was not said") { text(activity, "Studio isn’t answering") }
            scenario.moveToState(Lifecycle.State.CREATED)
            page = PAGE
            scenario.moveToState(Lifecycle.State.RESUMED)
            shown(activity)
            assertTrue(evaluate(activity, "location.search"), evaluate(activity, "location.search").contains("session=chat-9"))
        }
    }

    @Test fun theBlankPageOfAFailedLoadStartingLateDoesNotStopTheNextTry() {
        ActivityScenario.launch<ChatActivity>(chat()).use { scenario ->
            val activity = scenario.activity(); shown(activity)
            evaluate(activity, "window.before = true")
            instrumentation.runOnMainSync {
                val page = web(activity.window.decorView)!!
                ChatActivity::class.java.getDeclaredMethod("loadUi").apply { isAccessible = true }.invoke(activity)
                page.webViewClient.onPageStarted(page, "about:blank", null)
            }
            waitFor("The new try was stopped") { evaluate(activity, "!window.before && !!document.querySelector('h1')") == "true" }
        }
    }

    @Test fun nobodyAnsweringLeavesTheStuckWorkerForTheChoiceInTime() {
        ServerStore.get(context).add(laptop); hold = true
        ActivityScenario.launch<ChatActivity>(chat()).use {
            waitFor("Still waiting for a worker that never answers") { resumed(ConnectActivity::class.java) }
            screenView<ConnectActivity>(withText("No worker is answering")).check(matches(isDisplayed()))
        }
    }

    @Test fun anotherAppCannotPutWordsOnTheLaunchAndAnOldAddressDoesNotTrapIt() {
        ServerStore.get(context).apply { remove(studio.id); add(studio.copy(name = "Old address", baseUrl = "http://studio-fixture.example")) }
        val icons = context.packageManager.queryIntentActivities(Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_LAUNCHER).setPackage(context.packageName), 0)
        assertEquals("one icon", listOf(ICON), icons.map { it.activityInfo.name })
        ActivityScenario.launch<android.app.Activity>(Intent().setClassName(context, ICON).putExtra("auth_expired", true).putExtra("notice", "Injected words")).use {
            screenView<ConnectActivity>(withText("Choose a worker")).check(matches(isDisplayed()))
            val choice = awaitScreen(ConnectActivity::class.java)
            assertFalse(text(choice, "Injected words")); assertFalse(text(choice, "Your sign-in expired. Sign in again to restore your workers."))
            instrumentation.runOnMainSync { find(choice.window.decorView) { it.hasOnClickListeners() && find(it) { t -> (t as? android.widget.TextView)?.text?.toString() == "Old address" } != null }!!.performClick() }
            screenView<ChatActivity>(withText("HTTPS required")).check(matches(isDisplayed()))
            screenView<ChatActivity>(withText("This phone")).check(matches(isDisplayed()))
        }
    }

    private fun find(view: View, match: (View) -> Boolean): View? = if (match(view)) view else
        (view as? ViewGroup)?.let { group -> (0 until group.childCount).firstNotNullOfOrNull { find(group.getChildAt(it), match) } }
    private fun text(activity: android.app.Activity, words: String): Boolean {
        var found = false
        instrumentation.runOnMainSync { found = find(activity.window.decorView) { it.isShown && (it as? android.widget.TextView)?.text?.toString() == words } != null }
        return found
    }
    private companion object {
        const val ICON = "com.hobbycoders.aishuffle.ui.ServerListActivity"
        const val EMPTY = "<!doctype html><html><body><div style='display: contents'></div><script type='module' src='/mobile/_app/gone.js'></script></body></html>"
        const val PAGE = "<!doctype html><html><body><h1>Chat fixture</h1><script>addEventListener('open-session', (e) => { window.openedChat = e.detail.sessionId; window.openedPost = e.detail.focus; });</script></body></html>"
    }
}
