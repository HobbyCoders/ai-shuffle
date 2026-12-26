package com.hobbycoders.aishuffle.ui

import android.Manifest
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import android.os.Bundle
import android.text.InputType
import androidx.activity.result.contract.ActivityResultContracts
import androidx.core.content.ContextCompat
import com.hobbycoders.aishuffle.account.AccountRepository
import com.hobbycoders.aishuffle.account.PairingInput
import com.hobbycoders.aishuffle.account.WorkerEnrollment
import com.hobbycoders.aishuffle.data.ServerStore
import com.hobbycoders.aishuffle.model.Server
import com.hobbycoders.aishuffle.net.ApiClient
import com.hobbycoders.aishuffle.net.ApiResult
import android.widget.EditText
import com.journeyapps.barcodescanner.ScanContract
import com.journeyapps.barcodescanner.ScanOptions
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.delay
import kotlinx.coroutines.withTimeoutOrNull

class AddServerActivity : NativeScreen() {
    private var url: EditText? = null
    private lateinit var code: EditText
    private var direct = false
    private var approvedId: String? = null
    private val scan = registerForActivityResult(ScanContract()) { result ->
        result.contents?.let { raw ->
            try {
                if (raw.startsWith("aishuffle://worker/")) {
                    val value = PairingInput.workerCode(raw)
                    render(false); code.setText(value)
                    status.text = "QR scanned. Continue to review this worker."
                } else {
                    val pair = PairingInput.parseDirect(raw)
                    render(true); url?.setText(pair.origin); code.setText(pair.code)
                    status.text = "QR scanned. Review the worker address, then connect."
                }
            } catch (e: Exception) { status.text = e.message }
        }
    }
    private val camera = registerForActivityResult(ActivityResultContracts.RequestPermission()) { granted ->
        if (granted) launchScanner() else status.text = "Camera is off. You can still enter the pairing code."
    }
    private fun launchScanner() {
        scan.launch(ScanOptions().setCaptureActivity(QrCaptureActivity::class.java).setDesiredBarcodeFormats(ScanOptions.QR_CODE).setBeepEnabled(false).setPrompt("Scan your worker’s pairing QR code"))
    }
    private fun scanWorker() {
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED) launchScanner()
        else camera.launch(Manifest.permission.CAMERA)
    }
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        render(savedInstanceState?.getBoolean("direct") ?: false)
        url?.setText(savedInstanceState?.getString("worker_url").orEmpty())
        approvedId = savedInstanceState?.getString("approved_worker_id")
        if (approvedId != null) status.text = "Worker approved. Tap Continue to finish connecting. No new code is needed."
        receiveWorkerCode()
    }
    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent); setIntent(intent); receiveWorkerCode()
    }
    private fun receiveWorkerCode() {
        intent.getStringExtra("worker_link_code")?.let {
            intent.removeExtra("worker_link_code")
            runCatching { PairingInput.workerCode(it) }.onSuccess { value ->
                render(false); code.setText(value)
                status.text = "Signed in. Continue to review this worker."
            }
        }
    }
    private fun render(useUrl: Boolean) {
        direct = useUrl; url = null; approvedId = null
        heading("Link a worker", if (direct) "On your worker, open Settings → Devices and choose Add device. Pick Phone or browser, then Create code."
            else "On your worker, open Settings → Devices → Shuffle account. Choose Sign in, then Use my phone instead.")
        if (direct) {
            url = input("Worker URL").apply {
                inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
                isSaveEnabled = false
            }
        }
        code = input("Pairing code", true)
        note(if (direct) "The worker needs an HTTPS address. You can also paste its pairing link in Worker URL."
            else "Scan the QR code it shows, or enter the 12-character code beside it. Shuffle sets up remote access.")
        button(if (direct) "Connect worker" else "Continue") {
            if (direct) submitDirect() else submitAccount()
        }
        row("Scan QR code") { scanWorker() }
        row(if (direct) "Use an account connection code" else "Use a worker URL") { render(!direct) }
    }
    override fun onSaveInstanceState(outState: Bundle) {
        super.onSaveInstanceState(outState)
        outState.putBoolean("direct", direct)
        outState.putString("approved_worker_id", approvedId)
        outState.putString("worker_url", runCatching { PairingInput.origin(url?.text.toString()) }.getOrDefault(""))
    }
    private fun submitAccount() {
        approvedId?.let { id -> runWork { awaitWorker(id) }; return }
        try {
            val value = PairingInput.workerCode(code.text.toString())
            val repo = AccountRepository(this)
            if (repo.store.session() == null) {
                startActivity(Intent(this, AccountActivity::class.java).putExtra("worker_link_code", value))
                return
            }
            runWork {
                val worker = repo.lookupWorker(value)
                confirm("Add ${worker.getString("name")}?", "This worker will join your account and become reachable remotely. Only approve a worker you own. Phone tools stay off until you enable them.") {
                    runWork {
                        val id = repo.approveWorker(value)
                        approvedId = id; code.setText("")
                        awaitWorker(id)
                    }
                }
                status.text = "Review the worker to continue."
            }
        } catch (e: Exception) { status.text = e.message }
    }
    /** Linked: on to the worker itself, in place of every page that led here. */
    private fun open(worker: Server) { startActivity(ShellNavigation.chat(this, worker, picked = true)); finish() }
    private suspend fun awaitWorker(id: String) {
        val repo = AccountRepository(this)
        var lastFailure: String? = null
        status.text = "Worker approved. Setting up its remote connection…"
        val connected = withTimeoutOrNull(60_000) {
            repeat(24) {
                try {
                    if (repo.workerAvailable(id)) {
                        status.text = "Connecting your phone to the worker…"
                        repo.sync(id)
                        if (ServerStore.get(this@AddServerActivity).getAll().any { it.hubServerId == id && !it.needsAccountAuthorization }) {
                            return@withTimeoutOrNull true
                        }
                    }
                } catch (e: CancellationException) { throw e }
                catch (e: Exception) {
                    if (!WorkerEnrollment.retryable(e)) throw e
                    lastFailure = e.message
                    status.text = "${e.message.orEmpty()}\n\nYour approval is saved. Retrying the connection…"
                }
                delay(2500)
            }
            false
        }
        val worker = ServerStore.get(this).getAll().firstOrNull { it.hubServerId == id && !it.needsAccountAuthorization }
        if (connected == true && worker != null) { open(worker); return }
        status.text = listOfNotNull(lastFailure,
            "Worker approved. Keep Shuffle running on it. Tap Continue to try again. No new code is needed.").joinToString("\n\n")
    }
    private fun submitDirect() {
        try {
            val rawUrl = url?.text.toString().trim()
            val pair = if (rawUrl.contains('#')) PairingInput.parseDirect(rawUrl)
                else PairingInput.Pair(PairingInput.origin(rawUrl), PairingInput.code(code.text.toString()))
            url?.setText(pair.origin); code.setText(pair.code)
            val server = Server.create(java.net.URI(pair.origin).host, pair.origin, "")
            confirm("Connect to ${server.host}?", "This worker will receive the pairing code and this phone’s device information.") {
                runWork {
                    when (val result = ApiClient.registerDevice(server.baseUrl, "${Build.MANUFACTURER} ${Build.MODEL}", server.deviceId, null, null, pair.code)) {
                        is ApiResult.Success -> {
                            val linked = server.copy(apiKey = result.data.apiKey, deviceId = result.data.deviceId)
                            ServerStore.get(this@AddServerActivity).add(linked)
                            code.setText(""); open(linked)
                        }
                        is ApiResult.NeedsCfAccess -> status.text = "This address has a separate Cloudflare login gate. Use the worker’s Shuffle account connection."
                        is ApiResult.Failure -> status.text = result.message
                    }
                }
            }
        } catch (e: Exception) { status.text = e.message }
    }
}
