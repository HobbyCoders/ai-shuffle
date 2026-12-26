package com.hobbycoders.aishuffle.ui

import android.Manifest
import android.annotation.SuppressLint
import android.app.Activity
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.net.Uri
import android.content.pm.PackageManager
import android.os.Bundle
import android.view.View
import android.view.ViewGroup
import android.webkit.*
import android.widget.LinearLayout
import androidx.activity.OnBackPressedCallback
import androidx.core.content.ContextCompat
import androidx.core.widget.doAfterTextChanged
import androidx.lifecycle.lifecycleScope
import androidx.webkit.ScriptHandler
import androidx.webkit.WebMessageCompat
import androidx.webkit.WebViewCompat
import androidx.webkit.WebViewFeature
import com.hobbycoders.aishuffle.R
import com.hobbycoders.aishuffle.account.AccountRepository
import com.hobbycoders.aishuffle.account.PairingInput
import com.hobbycoders.aishuffle.account.ManagedWorkerRepair
import com.hobbycoders.aishuffle.account.WorkerRepairFailure
import com.hobbycoders.aishuffle.account.WorkerRepairSnapshot
import com.hobbycoders.aishuffle.data.ServerStore
import com.hobbycoders.aishuffle.model.Server
import com.hobbycoders.aishuffle.presence.PresenceState
import com.hobbycoders.aishuffle.presence.WorkerPresenceMonitor
import com.hobbycoders.aishuffle.net.ApiClient
import com.hobbycoders.aishuffle.net.ApiResult
import com.hobbycoders.aishuffle.tools.DeviceToolsRuntime
import kotlinx.coroutines.Job
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import java.io.ByteArrayInputStream

/**
 * The chat screen: the paired worker's phone UI (`https://<worker>/mobile/`,
 * see MobileUi) in a WebView that may show no other document and may talk to
 * nothing but that worker. The UI ships with the worker, so UI changes never
 * need a new APK; this activity owns only the native side.
 *
 * Nothing else is on screen: LoadingSurface covers the page until it has drawn, crosses
 * over to another worker, and says why when chat cannot open. A last-used worker that does
 * not answer gives way to the next one that does (WorkerFailover); one the owner has just
 * picked by hand never does. ChatOpening holds how far that is, with its deadlines.
 *
 * Native capabilities are restricted to the top-level phone UI page on the
 * paired worker; no JavascriptInterface. Over MobileUi.SHELL_BRIDGE the page
 * can list this phone's workers, connect to one of them and open the native
 * pages (ShellNavigation), nothing more; the older `?connect=` does the same
 * (WorkerSwitch). A page that never reports a worker bar of its own gets a
 * plain native one. The paired session is handed to the
 * page as a Bearer token through a document-start script, never as a cookie.
 * Voice calls are the page's own (the same as the website); the shell grants
 * the microphone and follows headset routes while the page has a call, and
 * keeps the call running behind the lock screen with an ongoing notification
 * (VoiceCallKeeper, VoiceCallService).
 */
class ChatActivity : NativeScreen() {
    private lateinit var server: Server
    private lateinit var web: WebView
    private var bootstrap: ScriptHandler? = null
    @Volatile private var sessionToken: String? = null
    @Volatile private var workerDocumentAllowed = false
    private val workerAssets = WorkerAssetLoader()
    /** A failed image/media/file load: clears itself (#1946). Created with the status overlay. */
    private lateinit var fileNotice: StatusNotice
    /** Anything else said over the page: a file saved or not, another worker opened, a switch refused. */
    private lateinit var notice: StatusNotice
    /** The present status text is in view and has been read out. */
    private var statusShown = true
    /**
     * Why the phone UI page itself failed to load (old worker, HTTP error), shown
     * instead of the page. Cleared only when this activity starts a new load:
     * WebView may report the error before or after onPageStarted.
     */
    private var pageFailure: String? = null
    private var pageLoads = 0
    private var sessionJob: Job? = null
    private var sessionAttempt = 0
    private lateinit var sessionOwner: ChatSessionOwner
    private var sharedAttempt: WebSessionBootstrap.Attempt? = null
    private var reloadOnSession = true
    private lateinit var downloads: ChatDownloads
    private lateinit var linkMenu: ChatLinkMenu
    private var switchJob: Job? = null
    private lateinit var surface: LoadingSurface
    private lateinit var root: View
    private val opening = ChatOpening(::later)
    private val reveal = PageReveal(::later, look = { seen -> web.evaluateJavascript(MobileUi.HAS_CONTENT) { seen(it == "true") } },
        blank = { cannotOpen("The worker answered, but its page stayed empty. Try again in a moment."); updateBar() },
        silent = { pageFailed(web, "Chat could not reach ${server.name}.", unreachable = true) }) {
        reloadOnSession = false // it drew after all: this page stays, and its next reload is checked again
        surface.lift(); updateBar()
    }
    private fun later(delay: Long, run: () -> Unit) { web.postDelayed({ if (!isDestroyed) run() }, delay) }
    /** Opened by the owner's own choice (a pick, a tapped notification) and not shown yet: never move on from it. */
    private var picked = false
    /** Another worker's chat is about to replace this one. */
    private var leaving = false
    private var slowJob: Job? = null
    private val switches by lazy { SwitchRequests(lifecycleScope, { WorkerConnections.authorize(this, it) }, ::signInExpired,
        answer = { id, refusal -> if (id != null) tellPage(MobileUi.connectEventScript(id, refusal)) else if (refusal != null) notice.show(refusal) },
        open = { openChat(it, byHand = true) }) }
    private val network by lazy { NetworkReturn(this) { if (opening.stage == ChatOpening.Stage.WAITING) startSession(reload = true) } }
    /** The network this phone was on when it last asked [server] for chat. */
    private var askedOn: String? = null
    /** The page asked for the workers (`worker-list`) and is still the one shown. */
    private var listWanted = false
    private var listSent: String? = null
    private val online = mutableMapOf<String, Boolean?>()
    private val presence by lazy { WorkerPresenceMonitor(this, lifecycleScope) { worker, seen ->
        online[worker.id] = when (seen.state) { PresenceState.ONLINE -> true; PresenceState.OFFLINE -> false; else -> null }
        web.removeCallbacks(sendWorkers); web.post(sendWorkers)
    } }
    private val sendWorkers = Runnable { tellWorkers() }
    /** The plain worker-name bar for a page that has none. Hidden until that is certain. */
    private var nativeBar: View? = null
    private var shellBridgeInstalled = false
    private var voiceRouting: VoiceAudioRouting? = null
    private lateinit var voiceCall: VoiceCallKeeper
    private lateinit var callNotifications: CallNotificationAsk
    private val pushPermission = registerForActivityResult(androidx.activity.result.contract.ActivityResultContracts.RequestPermission()) {
        notificationDialogOpen = false
        if (VoiceCallService.notificationsShown(this)) voiceCall.refresh() else voiceCall.notificationsOff()
        com.hobbycoders.aishuffle.push.PushRegistration.schedule(this)
        notificationRequestEnded()
    }
    private var notificationDialogOpen = false
    private val notificationPermission = registerForActivityResult(androidx.activity.result.contract.ActivityResultContracts.RequestPermission()) {
        notificationDialogOpen = false
        // Posted before the grant, the call's notification stayed hidden: post it again.
        if (VoiceCallService.notificationsShown(this)) voiceCall.refresh() else voiceCall.notificationsOff()
        notificationRequestEnded()
    }
    /** An answer usually comes before onResume, which retries. One that comes while resumed, or a failed launch, has no resume to follow. */
    private fun notificationRequestEnded() {
        notificationDialogOpen = false
        if (opening.stage == ChatOpening.Stage.SEARCHING) failOver()
    }
    /** What the loaded page said about drawing its own "Connected to" bar; null until told. */
    private var pageBar: Boolean? = null
    @get:androidx.annotation.VisibleForTesting internal val pageRendersWorkerBar get() = pageBar == true
    /** The page sent `ui-ready`: it reaches the native pages by itself and needs no bar. */
    private var pageReady = false
    @Volatile private var document = 0
    private var fileDocument = -1
    private var fileChooserOpen = false
    private var fileCallback: ValueCallback<Array<Uri>>? = null
    private val fileChooser = registerForActivityResult(androidx.activity.result.contract.ActivityResultContracts.StartActivityForResult()) { result ->
        fileChooserOpen = false
        val callback = fileCallback
        fileCallback = null
        val uris = ChatFileChooser.parseResult(result.resultCode, result.data)
        callback?.onReceiveValue(uris?.takeIf { fileDocument == document && validDocument() &&
            it.size in 1..32 && it.all { uri -> uri.scheme == "content" } })
    }
    private var microphone: PermissionRequest? = null
    private var microphoneDocument = -1
    private var microphoneDialogOpen = false
    private var microphoneReady = false
    private val microphonePermission = registerForActivityResult(androidx.activity.result.contract.ActivityResultContracts.RequestPermission()) { granted ->
        microphoneDialogOpen = false
        microphoneReady = granted
        if (!granted) { microphone?.deny(); microphone = null }
        else completeMicrophonePermission()
    }
    /** Signed out, or a worker was removed: a chat without its right to be open ends now, call and all, on screen or not. */
    private val accessEnded = object : BroadcastReceiver() {
        override fun onReceive(context: Context?, intent: Intent?) {
            if (intent?.action != AccountRepository.ACTION_CLEARED && authorized()) return
            endVoiceCall()
            web.stopLoading(); web.loadUrl("about:blank")
            if (intent?.action != AccountRepository.ACTION_CLEARED && lifecycle.currentState.isAtLeast(androidx.lifecycle.Lifecycle.State.STARTED)) startOver() else finish()
        }
    }
    @SuppressLint("SetJavaScriptEnabled")
    override fun onSaveInstanceState(outState: Bundle) {
        outState.putBoolean("notification_dialog_open", notificationDialogOpen)
        outState.putBoolean("picked", picked)
        super.onSaveInstanceState(outState)
    }
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        notificationDialogOpen = savedInstanceState?.getBoolean("notification_dialog_open") ?: false
        // A notification can name a worker that is no longer saved here.
        server = ServerStore.get(this).getById(intent.getStringExtra(EXTRA_SERVER_ID).orEmpty()) ?: run { startOver(); return }
        picked = savedInstanceState?.getBoolean("picked") ?: (intent.getBooleanExtra(EXTRA_PICKED, false) || intent.hasExtra("push_session_id"))
        try { PairingInput.origin(server.baseUrl) } catch (_: Exception) { heading("HTTPS required", "Pair this worker again using its HTTPS address. Existing insecure credentials will not be sent.")
            // Everything past here needs the address, but the owner can still go on.
            button("Add worker") { startActivity(ShellNavigation.addWorker(this)) }
            others().forEach { row(it.label) { it.run() } }
            return
        }
        sessionOwner = ChatSessionOwner(this, server)
        if (!authorized()) { startOver(); return }
        if (returnToCall(this, server.id, linkedSession(), linkedPost())) { leaving = true; return }
        ApiClient.warmUp(server)
        voiceCall = VoiceCallKeeper(this, server.id, server.name,
            visible = { lifecycle.currentState.isAtLeast(androidx.lifecycle.Lifecycle.State.STARTED) },
            microphoneAllowed = { ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED },
            send = { command -> if (voiceCall.document == document && validDocument()) web.evaluateJavascript(MobileUi.voiceCallEventScript(command), null) },
            keptAliveChanged = ::callKeptAliveChanged)
        replaceOlderChat()
        callNotifications = CallNotificationAsk(getSharedPreferences(CallNotificationAsk.PREFS, MODE_PRIVATE))
        web = WebView(this).apply { setBackgroundColor(color(R.color.surface)) }
        // getSettings starts Chromium synchronously. On a cold WebView 151,
        // registering a document-start script before this throws
        // "Must be started before we block!". Configure the view before any bridge
        // is installed, without loading a document or weakening origin checks.
        with(web.settings) {
            javaScriptEnabled = true; domStorageEnabled = true
            allowFileAccess = false; allowContentAccess = false
            mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
            javaScriptCanOpenWindowsAutomatically = false; setSupportMultipleWindows(false)
            mediaPlaybackRequiresUserGesture = true
            // Diagnostics only: the worker serves /mobile/ by path, not by user agent.
            userAgentString = WebUserAgent.decorate(userAgentString, appVersionName())
        }
        chatLayout()
        downloads = ChatDownloads(this, web, server, ::authorized, { sessionToken }) {
            notice.show(it, sticky = ChatTransfers.underWay(it))
        }
        downloads.install()
        linkMenu = ChatLinkMenu(this, web, ::validDocument).also { it.install() }
        installShellBridge()
        // The page is the worker's own origin and authenticates with the Bearer token;
        // no third-party cookies. A Cloudflare Access worker's CF cookie (installed below)
        // is first-party here and rides the page load and its API calls.
        CookieManager.getInstance().setAcceptThirdPartyCookies(web, false)
        web.webChromeClient = object : WebChromeClient() {
            override fun onConsoleMessage(message: ConsoleMessage?) = true
            override fun onShowFileChooser(view: WebView, callback: ValueCallback<Array<Uri>>, params: FileChooserParams): Boolean {
                if (!validDocument() || fileChooserOpen) { callback.onReceiveValue(null); return true }
                fileCallback = callback
                fileDocument = document
                return try { fileChooserOpen = true; fileChooser.launch(ChatFileChooser.intent(params)); true }
                catch (_: Exception) { fileChooserOpen = false; fileCallback = null; callback.onReceiveValue(null); true }
            }
            override fun onPermissionRequest(request: PermissionRequest) {
                // Off screen, only the page that owns a call the service keeps in the
                // foreground may reopen its microphone (a headset change, a silent track),
                // and only with Android's permission already granted: no dialog is shown.
                val backgroundCall = voiceCall.allowsBackgroundMicrophone(document)
                if (!validMicrophone(request) || microphoneDialogOpen || !(microphoneForeground() || backgroundCall)) { request.deny(); return }
                if (ContextCompat.checkSelfPermission(this@ChatActivity, Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED) {
                    request.grant(arrayOf(PermissionRequest.RESOURCE_AUDIO_CAPTURE))
                    microphoneGranted()
                } else if (!microphoneForeground()) {
                    request.deny()
                } else {
                    microphone?.deny()
                    microphone = request
                    microphoneDocument = document
                    microphoneReady = false
                    microphoneDialogOpen = true
                    microphonePermission.launch(Manifest.permission.RECORD_AUDIO)
                }
            }
            override fun onPermissionRequestCanceled(request: PermissionRequest) {
                if (microphone === request) microphone = null
            }
        }
        web.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
                // "Connected to" sheet: `/mobile/?connect=<origin>` asks to switch workers. Never loaded.
                if (WorkerSwitch.isRequest(server.baseUrl, request.url.toString())) {
                    if (request.isForMainFrame && validDocument())
                        connect(WorkerSwitch.decide(server.baseUrl, request.url.toString(), pairedWorkers()))
                    return true
                }
                // The phone UI's own routes are the only navigation the page may perform.
                if (MobileUi.isUiUrl(server.baseUrl, request.url.toString())) return false
                // Other worker links (attachments, /api files) save through SAF, never
                // navigate the privileged document or open an unauthenticated browser tab.
                val asset = WorkerAssetLoader.workerUrl(server.baseUrl, request.url.toString())
                if (asset != null) {
                    when (val navigation = ChatDownloadPolicy.navigation(server.baseUrl, asset, request.isForMainFrame, request.hasGesture())) {
                        is ChatDownloadPolicy.Navigation.Session -> if (validDocument()) view.loadUrl(navigation.url)
                        ChatDownloadPolicy.Navigation.Download -> downloads.fromUrl(asset, null, null, null, -1)
                        ChatDownloadPolicy.Navigation.Ignore -> Unit
                    }
                    return true
                }
                if (request.isForMainFrame && request.hasGesture() && request.url.scheme == "https") {
                    confirm("Open outside Shuffle?", "${request.url.host} opens in your browser. No account or server credential will be added.") {
                        runCatching { startActivity(Intent(Intent.ACTION_VIEW, request.url)) }
                    }
                }
                return true
            }
            override fun shouldInterceptRequest(view: WebView, request: WebResourceRequest): WebResourceResponse? {
                val url = request.url
                return when {
                    // The phone UI page and its hashed assets: public files the worker serves,
                    // loaded normally so they cache like any site's.
                    MobileUi.isUiUrl(server.baseUrl, url.toString()) ->
                        if (request.method == "GET" || request.method == "HEAD") uiFixture?.invoke(request) else blocked("Blocked")
                    WorkerAssetLoader.workerUrl(server.baseUrl, url.toString()) != null -> {
                        if (request.isForMainFrame) blocked("Chat opens the phone UI, not other worker pages.")
                        // The engine's automatic icon probe: not a page load, so never proxy it
                        // (a miss would surface as a file-load notice).
                        else if (url.path == "/favicon.ico") blocked("No icon")
                        // Explicitly authenticated fetch/SSE keep their existing API/CORS path.
                        // Element loads have no Authorization header and need the native stream.
                        else if (PairingInput.sameOrigin(server.baseUrl, url.toString()) &&
                            (request.method !in listOf("GET", "HEAD") || request.requestHeaders.keys.any { it.equals("Authorization", true) })) null
                        else {
                            val generation = document
                            val token = sessionToken
                            workerAssets.load(server, url.toString(), request.method, request.requestHeaders, token,
                                CookieManager.getInstance().getCookie(server.baseUrl),
                                request.requestHeaders.entries.firstOrNull { it.key.equals("User-Agent", true) }?.value ?: "AI-Shuffle-Android",
                                { workerDocumentAllowed && generation == document && token == sessionToken && authorized() },
                                status = { message ->
                                    view.post {
                                        if (generation == document && workerDocumentAllowed) fileNotice.show(message)
                                    }
                                },
                                loaded = { view.post { if (generation == document) fileNotice.clear() } })
                        }
                    }
                    else -> blocked("External content blocked")
                }
            }
            override fun onPageStarted(view: WebView, url: String, favicon: android.graphics.Bitmap?) {
                document++
                workerDocumentAllowed = MobileUi.isUiUrl(server.baseUrl, url)
                workerAssets.cancel()
                downloads.navigating()
                cancelPagePermissions()
                listWanted = false; presence.stop()
                // The blank page after a failed load may start late: stopping then would stop the next try.
                if (!workerDocumentAllowed) { if (url != "about:blank") view.stopLoading(); return }
                if (pageFailure != null) workerDocumentAllowed = false
                // The page loaded itself again (its worker was updated): what the last document said is void.
                else if (!reloadOnSession && reveal.document()) newDocument()
            }
            override fun onPageFinished(view: WebView, url: String) {
                if (MobileUi.isUiUrl(server.baseUrl, url)) {
                    // A chat being closed may still finish loading; it is not the one in use.
                    if (!isFinishing && pageFailure == null && workerDocumentAllowed && authorized()) {
                        ServerStore.get(this@ChatActivity).markUsed(server.id)
                        reveal.finished()
                        lookForFirstScreen(pageLoads)
                    }
                }
            }
            override fun onReceivedHttpError(view: WebView, request: WebResourceRequest, response: WebResourceResponse) {
                // A worker from before the phone UI moved to /mobile/ answers 404 here.
                if (request.isForMainFrame && MobileUi.isUiUrl(server.baseUrl, request.url.toString())) {
                    pageFailed(view, MobileUi.loadFailure(response.statusCode), WorkerFailover.unreachableHttp(response.statusCode))
                }
            }
            override fun onReceivedError(view: WebView, request: WebResourceRequest, error: WebResourceError) {
                // ERROR_UNKNOWN covers a load we replaced ourselves (Refresh chat); not a failure.
                if (pageFailure == null && request.isForMainFrame && error.errorCode != ERROR_UNKNOWN && MobileUi.isUiUrl(server.baseUrl, request.url.toString())) {
                    pageFailed(view, "Chat could not reach ${server.name}.", unreachable = true)
                }
            }
            override fun onReceivedSslError(view: WebView, handler: SslErrorHandler, error: android.net.http.SslError) {
                handler.cancel()
                val message = "HTTPS verification failed. Fix the worker’s certificate before reconnecting."
                if (MobileUi.isUiUrl(server.baseUrl, error.url)) pageFailed(view, message, unreachable = false) else notice.show(message)
            }
        }
        web.setDownloadListener(downloads::fromUrl)
        ContextCompat.registerReceiver(this, accessEnded, IntentFilter(AccountRepository.ACTION_CLEARED).apply { addAction(AccountRepository.ACTION_WORKERS_REMOVED) },
            ContextCompat.RECEIVER_NOT_EXPORTED)
        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                val entries = web.copyBackForwardList()
                val before = entries.getItemAtIndex(entries.currentIndex - 1)?.url
                when {
                    web.canGoBack() -> web.goBack()
                    // The page puts its home under a chat opened by a link. Until that page has been
                    // touched, canGoBack leaves such an entry out; the page itself can step onto it.
                    pageLoaded() && MobileUi.isUiUrl(server.baseUrl, before) -> web.evaluateJavascript("history.back()", null)
                    else -> finish()
                }
            }
        })
    }
    /**
     * A tapped notification opens chat above the one on screen, whose web session ends with it:
     * close that one, so Back never shows an expired page. One with a call up stays, and Back returns to it.
     */
    private fun replaceOlderChat() {
        closeOlderChats()
        open += this
    }
    private fun closeOlderChats() = open.filter { it !== this && !it.isFinishing && !it.voiceCall.active }.forEach { it.finish() }
    /** The chat a tapped notification names, when it is one of this worker's. */
    private fun linkedSession(): String? {
        val worker = intent.getStringExtra("push_worker_id") ?: return null
        return intent.getStringExtra("push_session_id")?.takeIf { com.hobbycoders.aishuffle.push.AttentionCommand.validId(it) &&
            com.hobbycoders.aishuffle.push.NeedsYouNotifications.server(this, worker)?.id == server.id }
    }
    private fun linkedPost() = intent.getStringExtra(com.hobbycoders.aishuffle.push.NeedsYouNotifications.EXTRA_FOCUS)
    /** Replace a failed phone UI page with a blank document; the surface says why, or another worker opens. */
    private fun pageFailed(view: WebView, message: String, unreachable: Boolean) {
        val load = pageLoads
        pageFailure = message
        workerDocumentAllowed = false
        reveal.stopped()
        // Only if a new try has not started a newer load meanwhile.
        view.post { if (!isDestroyed && load == pageLoads) { view.stopLoading(); view.loadUrl("about:blank") } }
        if (unreachable) failOver() else cannotOpen(message)
    }
    /** The app's front door again: this chat has no worker, or no right to it any more. */
    private fun startOver() { leaving = true; startActivity(ShellNavigation.restart(this)); finish() }
    private fun inFront() = !isFinishing && !isDestroyed && authorized() && lifecycle.currentState.isAtLeast(androidx.lifecycle.Lifecycle.State.RESUMED)
    private fun others(): List<LoadingSurface.Action> = listOfNotNull(
        LoadingSurface.Action("Open another worker") { startActivity(ConnectActivity.intent(this)) }.takeIf { pairedWorkers().size > 1 },
        LoadingSurface.Action("This phone") { startActivity(ShellNavigation.thisPhone(this)) })
    /** Covers the page while [server] opens. Already up after a launch or a switch, it just goes on. */
    private fun showOpening() { if (!surface.opening) surface.opening(server.name, others().first()) }
    /** The worker answered, but not with chat. */
    private fun cannotOpen(message: String, repair: Boolean = false) {
        opening.to(ChatOpening.Stage.FAILED)
        reloadOnSession = true
        val again = LoadingSurface.Action("Try again") { startSession(reload = true) }
        slowJob?.cancel()
        surface.stopped("${server.name} didn’t open", message, if (repair) LoadingSurface.Action("Reconnect this worker") {
            if (authorized()) startActivity(Intent(this, WorkerRepairActivity::class.java).putExtra(EXTRA_SERVER_ID, server.id))
        } else again, (if (repair) listOf(again) else emptyList()) + others())
    }
    /** The owner asked for this worker, so it stays this worker: say it is not there and let them choose. */
    private fun notAnswering() {
        opening.to(ChatOpening.Stage.WAITING)
        val offline = WorkerPresenceMonitor.network(this).id == null
        slowJob?.cancel()
        surface.stopped("${server.name} isn’t answering", if (offline) "This phone is offline. Chat opens once it is back online."
            else "It may be switched off, or on a network this phone can’t reach.",
            LoadingSurface.Action("Try again") { startSession(reload = true) }, others())
        network.start(since = askedOn)
    }
    /** The page came into view: what was held back until now. */
    private fun pageShown() {
        opening.to(ChatOpening.Stage.SHOWN)
        picked = false; intent.removeExtra(EXTRA_PICKED)
        for (extra in listOf("push_session_id", "push_worker_id", com.hobbycoders.aishuffle.push.NeedsYouNotifications.EXTRA_FOCUS)) intent.removeExtra(extra)
        updateBar()
        intent.getStringExtra(EXTRA_NOTICE)?.let { notice.show(it); intent.removeExtra(EXTRA_NOTICE) }
        askForNotifications()
    }
    private fun newDocument() { pageLoads++; pageBar = null; pageReady = false }
    private fun loadUi() {
        newDocument()
        pageFailure = null
        opening.to(ChatOpening.Stage.LOADING)
        reveal.loading()
        updateBar()
        // Kept until the page shows, so another try after a failed load still opens that chat.
        web.loadUrl(MobileUi.indexUrl(server.baseUrl) + pushQuery(linkedSession(), linkedPost()))
    }
    private fun blocked(message: String) = WebResourceResponse("text/plain", "UTF-8", 403, "Blocked", mapOf("Cache-Control" to "no-store"), ByteArrayInputStream(message.toByteArray()))
    private fun appVersionName(): String? =
        runCatching { packageManager.getPackageInfo(packageName, 0).versionName }.getOrNull()
    private fun chatLayout() {
        navigation(server.name, back = false)
        val toolbar = findViewById<LinearLayout>(R.id.screenToolbar)
        toolbar.setPadding(dp(20), 0, dp(4), 0)
        toolbar.visibility = View.GONE
        toolbar.addView(iconButton(R.drawable.ic_more, "More chat options") {
            sheet {
                title(server.name)
                row("Refresh chat") { startSession(reload = true) }
                if (pairedWorkers().size > 1) row("Open another worker") { startActivity(ConnectActivity.intent(this@ChatActivity)) }
                row("This phone") { startActivity(ShellNavigation.thisPhone(this@ChatActivity)) }
            }
        })
        nativeBar = toolbar
        (toolbar.parent as ViewGroup).removeView(toolbar)
        (status.parent as ViewGroup).removeView(status)
        // Status messages float above the page's bottom bar and take no layout space:
        // nothing in the page moves when one appears or goes (#1946).
        status.setPadding(dp(16), dp(12), dp(16), dp(12))
        status.setTextColor(color(R.color.ink))
        status.background = Look.panel(this, R.color.popover, 16, R.color.outline)
        status.elevation = dp(4).toFloat()
        fileNotice = StatusNotice(status)
        notice = StatusNotice(status)
        // Tap to dismiss.
        status.setOnClickListener { fileNotice.clear(); notice.clear(); status.text = "" }
        // As a live region it was read out again each time it moved or faded: say it once instead.
        status.accessibilityLiveRegion = View.ACCESSIBILITY_LIVE_REGION_NONE
        status.doAfterTextChanged { statusShown = it.isNullOrBlank(); if (!statusShown) { status.animate().cancel(); status.alpha = 0f; placeStatus() } }
        surface = LoadingSurface(this).apply { behind = web; lifted = ::pageShown }
        // Keep system bars and the keyboard outside the chat viewport. The WebView
        // gets all remaining height, with no surrounding ScrollView or status row.
        // NativeScreen applies insets to the content container, even after replacing its child.
        root = ChatScreenLayout.build(this, toolbar, status, web, surface, color(R.color.surface))
        setContentView(root)
        // The keyboard, a rotation, the fallback bar.
        web.addOnLayoutChangeListener { _, _, top, _, bottom, _, oldTop, _, oldBottom ->
            if (bottom - top != oldBottom - oldTop && status.visibility == View.VISIBLE) placeStatus()
        }
        showOpening()
    }
    /** Puts the status above the page's bottom bar, wherever that is now, and shows it there if it is new. */
    private fun placeStatus() {
        val sides = 2 * dp(ChatScreenLayout.GAP_DP)
        status.measure(View.MeasureSpec.makeMeasureSpec((root.width - sides).coerceAtLeast(0), View.MeasureSpec.EXACTLY),
            View.MeasureSpec.makeMeasureSpec(0, View.MeasureSpec.UNSPECIFIED))
        ChatScreenLayout.place(status, web, null)
        status.postDelayed(::showStatus, PLACE_MS) // a busy page
        if (validDocument()) web.evaluateJavascript(MobileUi.bottomTaken((status.measuredHeight / resources.displayMetrics.density).toInt())) { taken ->
            if (isDestroyed) return@evaluateJavascript
            ChatScreenLayout.place(status, web, taken.toDoubleOrNull())
            showStatus()
        }
    }
    private fun showStatus() {
        if (statusShown) return
        statusShown = true
        @Suppress("DEPRECATION") status.announceForAccessibility(status.text)
        status.animate().alpha(1f).setDuration(if (Look.motionAllowed()) Look.QUICK_MS else 0).start()
    }
    /** Night mode is handled here so a call survives it; the page restyles itself. */
    override fun onConfigurationChanged(newConfig: android.content.res.Configuration) {
        super.onConfigurationChanged(newConfig)
        if (!::surface.isInitialized) return
        val background = color(R.color.surface)
        window.setBackgroundDrawable(android.graphics.drawable.ColorDrawable(background))
        root.setBackgroundColor(background); surface.setBackgroundColor(background); web.setBackgroundColor(background)
        status.setTextColor(color(R.color.ink)); status.background = Look.panel(this, R.color.popover, 16, R.color.outline)
        updateBarContrast()
    }
    /** Open only this target's own paired session; no token or credential crosses workers. */
    private fun openChat(target: Server, byHand: Boolean, notice: String? = null) {
        if (leaving) return
        leaving = true
        surface.opening(target.name) {
            if (leaving && !isDestroyed) ShellNavigation.switchChat(this, target, byHand, notice)
        }
    }
    /** Workers this install may open: local pairings and the signed-in account's. */
    private fun pairedWorkers(): List<Server> = WorkerConnections.paired(this)
    /**
     * The page asked for another worker, by address (`?connect=`) or by id (`connect`, which
     * is told how it went). Only an already paired one is opened.
     */
    private fun connect(decision: WorkerSwitch.Decision, id: String? = null) = switches.request(decision, id)
    /** An older page does not say when it has drawn, so ask it until it has. */
    private fun lookForFirstScreen(load: Int) {
        if (load != pageLoads || !reveal.mustLook || !validDocument()) return
        web.evaluateJavascript(MobileUi.HAS_DRAWN) { drawn ->
            if (load != pageLoads) return@evaluateJavascript
            if (drawn == "true") reveal.drew() else later(if (surface.opening) PageReveal.LOOK_MS else PageReveal.ANSWER_MS) { lookForFirstScreen(load) }
        }
    }
    /** Dispatches one shell event into the page, only while it is this worker's phone UI. */
    private fun tellPage(script: String) { if (validDocument()) web.evaluateJavascript(script, null) }
    private fun listWorkers() {
        listSent = null
        presence.start(pairedWorkers(), AccountRepository(this).store.session())
        tellWorkers()
    }
    /** Sends the list when it differs from what the page has. */
    private fun tellWorkers() {
        if (!listWanted || !validDocument()) return
        val workers = pairedWorkers()
        val names = WorkerNames.forPage(workers, server.id, ServerStore.get(this)::workerName)
        val script = MobileUi.workersEventScript(workers.map { MobileUi.ListedWorker.of(it, names.getValue(it.id), online[it.id], it.id == server.id) })
        if (script != listSent) { listSent = script; tellPage(script) }
    }
    /** `shuffleShell`: the page reports its own chrome (MobileUi.SHELL_BRIDGE). Same scoping as `shuffleFileSave`. */
    private fun installShellBridge() {
        if (!WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER)) return
        WebViewCompat.addWebMessageListener(web, MobileUi.SHELL_BRIDGE, setOf(PairingInput.origin(server.baseUrl))) { _, message, origin, mainFrame, _ ->
            if (isFinishing || isDestroyed || message.type != WebMessageCompat.TYPE_STRING ||
                !ChatAccessPolicy.message(server.baseUrl, web.url, origin.toString(), mainFrame, authorized())) return@addWebMessageListener
            handleShellMessage(MobileUi.shellMessage(message.data))
        }
        shellBridgeInstalled = true
    }
    /** Called only after the bridge has checked the paired origin, main frame and authorization. */
    internal fun handleShellMessage(parsed: MobileUi.ShellMessage?) {
        when (parsed) {
            is MobileUi.ShellMessage.WorkerBar -> {
                pageBar = parsed.shown
                updateBar()
                if (parsed.shown) reveal.drewWorkerBar()
            }
            MobileUi.ShellMessage.UiReady -> { pageReady = true; updateBar(); reveal.ready() }
            MobileUi.ShellMessage.WorkerList -> { reveal.willReport(); listWanted = true; listWorkers() }
            is MobileUi.ShellMessage.Connect -> connect(WorkerSwitch.decideId(server.id, parsed.worker, pairedWorkers()), parsed.worker)
            MobileUi.ShellMessage.OpenWorkers, MobileUi.ShellMessage.AddWorker, is MobileUi.ShellMessage.OpenAppSettings ->
                ShellNavigation.intent(this, parsed)?.let { startActivity(it) }
            is MobileUi.ShellMessage.VoiceCall -> {
                if (parsed.active) {
                    if (voiceRouting == null) voiceRouting = VoiceAudioRouting(this) {
                        if (validDocument()) web.evaluateJavascript("window.dispatchEvent(new Event('voiceaudiochange'))", null)
                    }
                    voiceRouting?.start()
                    voiceCall.started(document)
                    callKeptAlive()
                } else endVoiceCall()
            }
            is MobileUi.ShellMessage.VoiceCallState -> {
                voiceCall.update(document, parsed)
                if (parsed.status == "live") askForCallNotifications()
            }
            null -> Unit
        }
    }
    private fun updateBar() {
        // A page loading itself again keeps the bar it had until the new document says.
        if (pageBar == null && reveal.pending && !surface.showing) return
        val needed = pageBar?.not() ?: (!pageReady && !surface.showing)
        nativeBar?.visibility = if (needed) View.VISIBLE else View.GONE
    }
    private fun authorized() = ::sessionOwner.isInitialized && sessionOwner.current()
    private fun validDocument() = ::web.isInitialized && !isFinishing && !isDestroyed &&
        ChatAccessPolicy.document(server.baseUrl, web.url, authorized())
    private fun validMicrophone(request: PermissionRequest) = validDocument() &&
        ChatAccessPolicy.microphone(server.baseUrl, web.url, request.origin.toString(), request.resources, authorized())
    private fun microphoneForeground() = hasWindowFocus() && lifecycle.currentState.isAtLeast(androidx.lifecycle.Lifecycle.State.RESUMED)
    private fun completeMicrophonePermission() {
        val request = microphone ?: return
        if (microphoneDocument != document || !validMicrophone(request)) {
            request.deny(); microphone = null; microphoneReady = false
        } else if (microphoneReady && microphoneForeground()) {
            microphone = null; microphoneReady = false
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED) {
                request.grant(arrayOf(PermissionRequest.RESOURCE_AUDIO_CAPTURE))
                microphoneGranted()
            } else request.deny()
        }
    }
    /** The page has its microphone: a call waiting for it can now be kept alive. */
    private fun microphoneGranted() {
        if (!voiceCall.active) return
        callKeptAlive()
        askForCallNotifications()
    }
    /** Asks for the call's service while chat is on screen ([callKeptAliveChanged] follows). */
    private fun callKeptAlive() { voiceCall.keepAlive() }
    private var rendererPriority: Pair<Int, Boolean>? = null
    /**
     * The service went foreground: the renderer keeps its priority off screen. Or it
     * no longer keeps the call alive: restore the renderer, and if chat is already
     * off screen pause it as onStop would have.
     */
    private fun callKeptAliveChanged(kept: Boolean) {
        if (!::web.isInitialized || isDestroyed) return
        if (kept) {
            if (rendererPriority == null) rendererPriority = web.rendererRequestedPriority to web.rendererPriorityWaivedWhenNotVisible
            web.setRendererPriorityPolicy(WebView.RENDERER_PRIORITY_IMPORTANT, false)
            askForCallNotifications()
            return
        }
        rendererPriority?.let { (priority, waived) -> web.setRendererPriorityPolicy(priority, waived) }
        rendererPriority = null
        if (!lifecycle.currentState.isAtLeast(androidx.lifecycle.Lifecycle.State.STARTED)) web.onPause()
    }
    private fun endVoiceCall() {
        voiceRouting?.stop()
        if (::voiceCall.isInitialized) voiceCall.ended()
    }
    /**
     * Android 13+: ask once, on a call that is kept alive, only while chat is on
     * screen and after its microphone grant (two permission dialogs cannot share
     * the screen); retried on resume until shown. It counts as asked only once the
     * dialog was launched (CallNotificationAsk). If the notification cannot show,
     * the call still runs; the page says so.
     */
    private fun askForCallNotifications() {
        val next = callNotifications.next(voiceCall.keptAlive,
            visible = lifecycle.currentState.isAtLeast(androidx.lifecycle.Lifecycle.State.RESUMED),
            dialogOpen = notificationDialogOpen || microphoneDialogOpen,
            shown = VoiceCallService.notificationsShown(this),
            granted = android.os.Build.VERSION.SDK_INT < 33 ||
                ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) == PackageManager.PERMISSION_GRANTED)
        when (next) {
            CallNotificationAsk.Next.NOTHING -> Unit
            CallNotificationAsk.Next.TELL_PAGE -> voiceCall.notificationsOff()
            CallNotificationAsk.Next.ASK -> {
                notificationDialogOpen = true
                runCatching { notificationPermission.launch(Manifest.permission.POST_NOTIFICATIONS) }
                    .onSuccess { callNotifications.launched() }
                    .onFailure { notificationRequestEnded() }
            }
        }
    }
    private fun cancelPagePermissions() {
        endVoiceCall()
        microphone?.deny(); microphone = null; microphoneReady = false
        fileCallback?.onReceiveValue(null); fileCallback = null
    }
    override fun onPause() {
        if (::web.isInitialized) DeviceToolsRuntime.detach(this)
        super.onPause()
    }
    override fun onStop() {
        if (::downloads.isInitialized) downloads.background()
        // A call kept alive (VoiceCallService) keeps its page running: audio, socket
        // and timers. Without one, chat pauses as before. A pending microphone request
        // is never the call's own reopen (that is granted at once, see onPermissionRequest),
        // so it is denied as before.
        val callRunning = ::voiceCall.isInitialized && voiceCall.keepsRunningInBackground()
        if (::web.isInitialized) switches.interrupted() // while the page still runs
        // The Android permission UI can stop this activity. Keep its request until
        // the result, then recheck both the document generation and account.
        if (!microphoneDialogOpen) { microphone?.deny(); microphone = null; microphoneReady = false }
        if (::web.isInitialized) { DeviceToolsRuntime.detach(this); if (!callRunning) web.onPause() }
        sessionAttempt++
        WebSessionBootstrap.cancel(sharedAttempt)
        sessionJob?.cancel()
        switchJob?.cancel(); slowJob?.cancel()
        opening.hidden(); reveal.hidden()
        // Off screen no switch goes on: onResume uncovers the page again.
        if (!isFinishing) leaving = false
        if (::web.isInitialized) { network.stop(); presence.stop() }
        super.onStop()
    }
    override fun onResume() {
        super.onResume()
        if (::web.isInitialized) {
            if (!authorized()) startOver()
            else {
                leaving = false
                web.onResume(); web.post { completeMicrophonePermission(); callKeptAlive(); askForCallNotifications() }
                DeviceToolsRuntime.attach(this, server)
                askForNotifications()
                if (listWanted) listWorkers()
                com.hobbycoders.aishuffle.push.PushRegistration.schedule(this)
                web.post {
                    if (!isFinishing && authorized()) {
                        reveal.resumed()
                        when (opening.resumed(picked)) {
                            ChatOpening.Next.ASK -> startSession()
                            ChatOpening.Next.SEARCH -> failOver()
                            ChatOpening.Next.NOTHING -> {
                                // A switch that was interrupted before the other chat opened.
                                if (surface.opening && !reveal.pending && !leaving && pageLoaded()) surface.lift()
                            }
                        }
                    }
                }
            }
        } else if (ServerStore.get(this).getById(server.id) == null) startOver() // it only said why it may not open that worker
    }
    /** Once, and only over a page: never over an empty or loading screen (PushPermission keeps the ask-once rule). */
    private fun askForNotifications() {
        if (surface.showing || !pageLoaded() || !inFront() || notificationDialogOpen || microphoneDialogOpen || voiceCall.keptAlive) return
        com.hobbycoders.aishuffle.push.PushPermission.ask(this, dialogOpen = { notificationDialogOpen = it }) {
            runCatching { pushPermission.launch(it) }.onFailure { notificationRequestEnded() }
        }
    }
    override fun onWindowFocusChanged(hasFocus: Boolean) { super.onWindowFocusChanged(hasFocus); if (hasFocus && ::web.isInitialized) completeMicrophonePermission() }
    /** Whether the phone UI is on screen (as opposed to nothing / about:blank / a failed load). */
    private fun pageLoaded() = MobileUi.isUiUrl(server.baseUrl, web.url) && pageFailure == null
    /**
     * Hand the page its runtime: worker origin + Bearer token, installed before
     * any page script runs (document start) and pushed into an already-loaded
     * page without a reload.
     */
    private fun installRuntime(token: String): Boolean {
        if (!WebViewFeature.isFeatureSupported(WebViewFeature.DOCUMENT_START_SCRIPT)) {
            cannotOpen("Update Android System WebView, then try again.")
            return false
        }
        workerAssets.cancel()
        bootstrap?.remove()
        val capabilities = MobileUi.CAPABILITIES.filter { it != "file-save" || downloads.available }
        bootstrap = WebViewCompat.addDocumentStartJavaScript(web,
            MobileUi.bootstrapScript(server.baseUrl, token, appVersionName(), android.os.Build.MODEL, server.hasCfAccess, capabilities),
            setOf(PairingInput.origin(server.baseUrl)))
        sessionToken = token
        if (pageLoaded()) web.evaluateJavascript(MobileUi.tokenUpdateScript(token), null)
        return true
    }
    private fun startSession(reload: Boolean = false) {
        if (sessionJob?.isActive == true || !lifecycle.currentState.isAtLeast(androidx.lifecycle.Lifecycle.State.RESUMED)) return
        switchJob?.cancel(); slowJob?.cancel()
        network.stop()
        askedOn = WorkerPresenceMonitor.network(this).id
        if (reload) reloadOnSession = true
        if (reloadOnSession) reveal.stopped() // the page there now is on its way out
        val attempt = ++sessionAttempt
        val shared = WebSessionBootstrap.begin(server.baseUrl).also { sharedAttempt = it }
        fun owns() = !isFinishing && !isDestroyed && authorized() && attempt == sessionAttempt &&
            lifecycle.currentState.isAtLeast(androidx.lifecycle.Lifecycle.State.RESUMED)
        fun stopAsking() { sessionAttempt++; WebSessionBootstrap.cancel(shared); sessionJob?.cancel() }
        opening.to(ChatOpening.Stage.ASKING, ChatOpening.ASK_MS) { stopAsking(); failOver() }
        fileNotice.clear(); status.text = ""
        showOpening()
        if (WorkerFailover.next(picked) == WorkerFailover.Next.SEARCH_OTHERS) slowJob = lifecycleScope.launch {
            delay(WorkerConnections.PROMPT_MS)
            val slow = WorkerConnections.insteadOf(this@ChatActivity, server)
            if (slow == WorkerConnections.Slow.Answers || !owns() || opening.stage != ChatOpening.Stage.ASKING) return@launch
            stopAsking()
            opening.to(ChatOpening.Stage.SEARCHING)
            moveOn((slow as? WorkerConnections.Slow.Instead)?.server)
        }
        sessionJob = lifecycleScope.launch {
            if (server.hasCfAccess) ApiClient.fetchCfAuthorizationCookie(server)?.let { cookie ->
                // HttpOnly and worker-only; SameSite=None as Cloudflare Access issues it.
                val saved = WebSessionBootstrap.installCookie(shared, ::owns) { done ->
                    CookieManager.getInstance().setCookie(server.baseUrl, "$cookie; Path=/; Secure; HttpOnly; SameSite=None", done)
                }
                if (!saved) { cannotOpen("The Cloudflare Access cookie could not be saved."); return@launch }
            }
            when (val result = WebSessionBootstrap.mint(server, shared, ::owns)) {
                is ApiResult.Success -> {
                    if (!result.data.matches(Regex("[A-Za-z0-9_-]{1,4096}"))) {
                        cannotOpen("The worker returned an invalid chat authorization. Update the worker, then try again.")
                        return@launch
                    }
                    if (!owns() || !WebSessionBootstrap.current(shared)) return@launch
                    if (!installRuntime(result.data)) return@launch
                    slowJob?.cancel()
                    if (reloadOnSession || !pageLoaded()) { reloadOnSession = false; loadUi() }
                    else surface.lift()
                    learnName(result.data)
                }
                is ApiResult.Failure -> {
                    if (result.statusCode == 401 && server.accountId != null) {
                        try {
                            val snapshot = WorkerRepairSnapshot(this@ChatActivity, server)
                            snapshot.check()
                            ManagedWorkerRepair.verify(server)
                            snapshot.check()
                            if (owns() && WebSessionBootstrap.current(shared)) cannotOpen(result.message, repair = true)
                        } catch (error: CancellationException) { throw error }
                        catch (error: Exception) {
                            if (owns() && WebSessionBootstrap.current(shared)) cannotOpen(result.message + "\n" +
                                ((error as? WorkerRepairFailure)?.message ?: "This worker could not be verified for repair. Refresh your workers and try again."))
                        }
                    } else if (WorkerFailover.unreachableHttp(result.statusCode) && owns() && WebSessionBootstrap.current(shared)) {
                        failOver()
                    } else if (owns()) cannotOpen(result.message)
                }
                is ApiResult.NeedsCfAccess -> cannotOpen("Cloudflare Access rejected this device. Pair the worker again with a valid service token.")
            }
        }
    }
    /** A worker paired by address is asked its own name, for the pages of other workers (WorkerNames). */
    private fun learnName(token: String) {
        if (server.accountId == null) lifecycleScope.launch {
            val named = ApiClient.ownName(server, token) as? ApiResult.Success ?: return@launch
            if (!authorized()) return@launch
            ServerStore.get(this@ChatActivity).setWorkerName(server.id, named.data)
            tellWorkers()
        }
    }
    /** [server] did not answer. [target] does; without one nobody does. A search that ended behind a dialog or off screen runs again later. */
    private fun moveOn(target: Server?) {
        if (notificationDialogOpen || !inFront()) return
        if (target != null) openChat(target, byHand = false, notice = "${server.name} isn’t answering. Opened ${target.name}.")
        else { leaving = true; startActivity(ConnectActivity.intent(this, searching = true)); finish() }
    }
    /**
     * A failed worker is quarantined across activities, so two broken workers cannot bounce us back and forth.
     * Waits for an open notification request: opening another worker would finish the activity that owns the prompt.
     */
    private fun failOver() {
        opening.to(ChatOpening.Stage.SEARCHING)
        if (switchJob?.isActive == true || leaving || notificationDialogOpen || !inFront()) return
        slowJob?.cancel()
        if (WorkerFailover.next(picked) == WorkerFailover.Next.OFFER_CHOICE) { notAnswering(); return }
        showOpening()
        switchJob = lifecycleScope.launch {
            moveOn(WorkerConnections.reachable(this@ChatActivity, server))
        }
    }
    override fun onDestroy() {
        open -= this
        endVoiceCall()
        workerDocumentAllowed = false
        workerAssets.cancel()
        if (::fileNotice.isInitialized) { fileNotice.clear(); notice.clear() }
        WebSessionBootstrap.cancel(sharedAttempt)
        cancelPagePermissions()
        if (::downloads.isInitialized) downloads.close()
        if (::linkMenu.isInitialized) linkMenu.close()
        bootstrap?.remove(); bootstrap = null
        if (shellBridgeInstalled && ::web.isInitialized) runCatching { WebViewCompat.removeWebMessageListener(web, MobileUi.SHELL_BRIDGE) }
        if (::web.isInitialized) {
            runCatching { unregisterReceiver(accessEnded) }
            // WebView.destroy() is only valid once the view is out of the view
            // system; a destroyed view still attached keeps receiving window
            // callbacks during the activity's own teardown (as OfflineDemoActivity).
            (web.parent as? ViewGroup)?.removeView(web)
            web.stopLoading(); web.clearHistory(); web.destroy()
        }
        super.onDestroy()
    }
    companion object {
        const val EXTRA_SERVER_ID = "server_id"
        /** How long a notice waits for the page to say where its bottom bar is. */
        private const val PLACE_MS = 250L
        /** The chats that exist now, oldest first: one, or more above a live call ([replaceOlderChat]). */
        private val open = mutableListOf<ChatActivity>()
        /**
         * The one answer to "open [worker]" while it has a live call, asked by every way into chat
         * before it starts or clears anything ([ShellNavigation.openChat], [onCreate]): a second chat
         * would take over the call's session and cut it off, so the page that has the call comes to
         * the front instead, and shows [chat] at [post] when a notification named one.
         * False: no such call, so open the worker as usual.
         */
        internal fun returnToCall(from: Activity, worker: String, chat: String? = null, post: String? = null): Boolean {
            val call = open.lastOrNull { it.voiceCall.active }?.takeIf { it !== from && it.server.id == worker && it.validDocument() } ?: return false
            // Nothing loads here, so this is where the worker becomes the one the next launch opens.
            ServerStore.get(from).markUsed(worker)
            // Android picks the topmost chat, so none may be left above the call.
            if (from is ChatActivity) from.finish()
            call.closeOlderChats()
            call.startActivity(Intent(call, ChatActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP or Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_NO_ANIMATION))
            if (chat != null) call.tellPage(MobileUi.openSessionScript(chat, post))
            return true
        }
        /**
         * The phone UI address query for a tapped notification: the chat, and
         * the agent post card to scroll to (#2261). Both are plain ids; a focus
         * goes only with a chat, and the page checks it again before use.
         */
        internal fun pushQuery(session: String?, focus: String?): String {
            if (session == null || !com.hobbycoders.aishuffle.push.AttentionCommand.validId(session)) return ""
            val card = focus?.takeIf { com.hobbycoders.aishuffle.push.AgentNotice.validFocus(it) }
            return "?session=$session" + (card?.let { "&focus=$it" } ?: "")
        }
        /** The owner chose this worker by hand (WorkerFailover.next). */
        const val EXTRA_PICKED = "picked"
        /** Said once the page shows. */
        const val EXTRA_NOTICE = "notice"
        /** Instrumentation tests only: answers phone UI requests for a fixture worker that has no network. */
        @androidx.annotation.VisibleForTesting @Volatile internal var uiFixture: ((WebResourceRequest) -> WebResourceResponse?)? = null
    }
}
