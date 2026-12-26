package com.hobbycoders.aishuffle.ui

import android.os.Bundle
import android.view.KeyEvent
import android.view.View
import android.widget.TextView
import androidx.appcompat.app.AppCompatActivity
import com.google.zxing.client.android.Intents
import com.hobbycoders.aishuffle.R
import com.journeyapps.barcodescanner.CaptureManager
import com.journeyapps.barcodescanner.DecoratedBarcodeView

/** AndroidX host for ZXing's camera lifecycle, shared by both pairing flows. */
class QrCaptureActivity : AppCompatActivity() {
    private lateinit var capture: CaptureManager
    private lateinit var barcodeScanner: DecoratedBarcodeView

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_qr_capture)
        protectSystemInsets()
        findViewById<TextView>(R.id.scannerTitle).typeface = Look.semibold(this)
        findViewById<View>(R.id.screenBack).apply {
            Look.pressable(this)
            setOnClickListener {
                setResult(RESULT_CANCELED)
                finish()
            }
        }
        barcodeScanner = findViewById(R.id.zxing_barcode_scanner)
        barcodeScanner.viewFinder.setLaserVisibility(false)
        barcodeScanner.setStatusText("Point the camera at the QR code.")
        barcodeScanner.statusView.apply {
            typeface = Look.regular(this@QrCaptureActivity); textSize = 15f
            val gap = Look.dp(this@QrCaptureActivity, 16); setPadding(gap, gap, gap, gap)
        }
        capture = object : CaptureManager(this, barcodeScanner) {
            /** The library's own alert, for a camera that is missing, busy or not allowed. */
            override fun displayFrameworkBugMessageAndExit(message: String?) {
                if (isFinishing || isDestroyed) return
                Sheet(this@QrCaptureActivity).apply {
                    question("The camera didn’t open")
                    note("Enter the code by hand, or allow the camera for AI Shuffle in Android settings and try again.")
                    primary("Enter the code") { dialog.dismiss() }
                    dialog.setOnDismissListener { closeAndFinish() }
                    show()
                }
            }
        }
        // ScanOptions defaults to a runtime orientation lock, even when the
        // manifest is unrestricted. Allow rotation and large-screen resizing.
        intent.putExtra(Intents.Scan.ORIENTATION_LOCKED, false)
        capture.initializeFromIntent(intent, savedInstanceState)
        capture.decode()
    }

    override fun onResume() {
        super.onResume()
        capture.onResume()
    }

    override fun onPause() {
        super.onPause()
        capture.onPause()
    }

    override fun onDestroy() {
        super.onDestroy()
        capture.onDestroy()
    }

    override fun onSaveInstanceState(outState: Bundle) {
        super.onSaveInstanceState(outState)
        capture.onSaveInstanceState(outState)
    }

    override fun onRequestPermissionsResult(requestCode: Int, permissions: Array<out String>, grantResults: IntArray) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        capture.onRequestPermissionsResult(requestCode, permissions, grantResults)
    }

    override fun onKeyDown(keyCode: Int, event: KeyEvent): Boolean =
        barcodeScanner.onKeyDown(keyCode, event) || super.onKeyDown(keyCode, event)
}
