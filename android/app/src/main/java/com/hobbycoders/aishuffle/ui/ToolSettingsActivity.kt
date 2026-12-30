package com.hobbycoders.aishuffle.ui

import android.content.Intent
import android.os.Bundle
import android.provider.Settings
import androidx.lifecycle.lifecycleScope
import androidx.lifecycle.repeatOnLifecycle
import androidx.lifecycle.Lifecycle
import kotlinx.coroutines.flow.combine
import kotlinx.coroutines.launch
import com.hobbycoders.aishuffle.BuildConfig
import com.hobbycoders.aishuffle.data.ServerStore
import com.hobbycoders.aishuffle.tools.*

/**
 * Consent to let one worker use this phone. Each control has one short line; everything
 * consent depends on is in the sheet that asks for it, above its button, and can be read
 * again at any time under "What tools can do".
 */
class ToolSettingsActivity : NativeScreen() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        lifecycleScope.launch { repeatOnLifecycle(Lifecycle.State.RESUMED) {
            combine(DeviceToolsRuntime.availability, DeviceToolsRuntime.refusal) { value, refusal -> value to refusal?.second }.collect { (value, refusal) ->
                status.text = when (value) {
                    "offline" -> "This worker is offline. Check its connection; no command will be replayed."
                    "unsupported_server" -> "This worker does not support Android tools. App control stopped; update the worker or choose another."
                    "authorization_revoked" -> if (refusal.isNullOrBlank()) STOPPED else "$refusal $PICK_AGAIN"
                    "signed_out" -> STOPPED
                    "cross_app_consent_required" -> "App control is available. Each request still needs local consent."
                    "foreground_only" -> "Standard tools available while Shuffle is visible."
                    "secure_storage_unavailable" -> "Secure storage is unavailable. Unlock this phone and reopen Shuffle."
                    else -> ""
                }
            }
        } }
        intent.getStringExtra("server_id")?.let { id ->
            // Not when Android rebuilds this screen: nobody picked the worker again.
            ServerStore.get(this).getById(id)?.let { DeviceToolsRuntime.attach(this, it, picked = savedInstanceState == null) }
        }
    }
    override fun onResume() { super.onResume(); render(); attachSelected() }
    private fun attachSelected() { ServerStore.get(this).selectedToolsServer()?.let { DeviceToolsRuntime.attach(this, it) } }
    private fun render() {
        val prefs = ToolsPreferences(this)
        val store = ServerStore.get(this)
        val selected = store.selectedToolsServer()
        heading("Phone tools", "One worker can ask to use this phone. Each screen action needs a new approval here.")
        row("Worker", selected?.let(WorkerRows::address), selected?.name ?: "None") {
            val servers = store.getAll().filterNot { it.needsAccountAuthorization }
            if (servers.isEmpty()) { status.text = "Link a worker first."; return@row }
            sheet {
                title("Worker for phone tools")
                for (server in servers) choice(server.name, WorkerRows.address(server), checked = server.id == selected?.id, single = true) {
                    if (server.id != selected?.id) prefs.setCrossAppEnabled(false)
                    DeviceToolsRuntime.attach(this@ToolSettingsActivity, server, picked = true); render()
                }
            }
        }
        section("Standard tools")
        row(if (prefs.enabled) "Turn off standard tools" else "Turn on standard tools",
            "Links, maps, timers and calendar, while Shuffle is visible", if (prefs.enabled) "On" else "Off") {
            if (prefs.enabled) { prefs.setEnabled(false); render() }
            else if (selected == null) status.text = "Choose a worker first."
            else ask("Allow phone tools?", "${selected.name} can request phone actions while Shuffle is visible. You can turn this off at any time.",
                STANDARD, CONFIRMED, VOICE) { prefs.setEnabled(true); attachSelected(); render() }
        }
        section("App control")
        if (!BuildConfig.APP_CONTROL) {
            note("App control isn't part of the Google Play version. The APK from hobbycoders.com includes it.")
            details()
            return
        }
        val connected = ShuffleAccessibilityService.current != null && prefs.accessibilityEnabled
        row(if (prefs.crossAppEnabled) "Stop using other apps" else "Allow while using other apps",
            "Works in the apps you choose; you approve every request", if (prefs.crossAppEnabled) "On" else "Off") {
            if (prefs.crossAppEnabled) { prefs.setCrossAppEnabled(false); render() }
            else if (!prefs.enabled || selected == null) status.text = "Choose a worker and turn on standard tools first."
            else if (ShuffleAccessibilityService.current == null || !prefs.accessibilityEnabled) status.text = "Enable AI Shuffle in Android Accessibility settings, then return here."
            else if (prefs.allowedApps.isEmpty()) status.text = "Choose at least one allowed app first."
            else ask("Allow while using other apps?", "${selected.name} may request screen actions while Shuffle is not visible.",
                APP_CONTROL, BLOCKED, WHILE_AWAY) { prefs.setCrossAppEnabled(true); render() }
        }
        row("Open Android Accessibility settings", "App control needs AI Shuffle on there", if (connected) "Connected" else "Not connected") {
            sheet {
                question("Open Accessibility settings?"); note(ACCESSIBILITY); note(APP_CONTROL); note(BLOCKED)
                primary("Open settings") { dialog.dismiss(); startActivity(Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS)) }
                secondary("Cancel")
            }
        }
        row("Choose allowed apps", "Only ordinary content apps you trust", prefs.allowedApps.size.toString()) {
            val apps = AppControlPolicy.candidates(this).entries.toList()
            if (apps.isEmpty()) { status.text = "No eligible apps installed. Install a non-system content app, then return here."; return@row }
            val chosen = apps.map { it.key }.filter { it in prefs.allowedApps }.toMutableSet()
            sheet {
                title("Allowed apps")
                note(APPS)
                for (app in apps) choice(app.value, app.key, checked = app.key in chosen, single = false) { on -> if (on) chosen += app.key else chosen -= app.key }
                primary("Save apps") { dialog.dismiss(); prefs.setAllowedApps(chosen.toSet()); render() }
                secondary("Cancel")
            }
        }
        details()
    }

    /** What [message] and [facts] say is read before the button that agrees to it. */
    private fun ask(title: String, message: String, vararg facts: String, allow: () -> Unit) {
        sheet {
            question(title); note(message)
            for (fact in facts) note(fact)
            primary("Allow") { dialog.dismiss(); allow() }
            secondary("Cancel")
        }
    }

    private fun details() {
        section("Details")
        row("What tools can do", "And what stays blocked") {
            sheet {
                title("What tools can do")
                for (fact in if (BuildConfig.APP_CONTROL) STANDARD_FACTS + APP_FACTS else STANDARD_FACTS) note(fact)
                secondary("Done")
            }
        }
    }

    internal companion object {
        const val STOPPED = "Tools stopped. Choose the worker again to see why, sign in again, or choose another worker."
        const val PICK_AGAIN = "To check again, choose the worker again."
        const val STANDARD = "Standard tools work while Shuffle is visible: open apps, maps and web links, prepare alarms, timers and calendar events."
        const val CONFIRMED = "Android confirmation screens control calls, messages and saving events. Location requires permission and separate consent."
        const val VOICE = "Voice starts separately and stops when you leave the voice screen."
        const val APP_CONTROL = "App control reads or changes only the apps you allow. Every request, including reading the screen, shows the named app, the exact action and Allow once / Deny."
        const val BLOCKED = "Password, payment, permission and security screens are blocked."
        const val WHILE_AWAY = "A persistent Shuffle privacy strip has a Stop button. No microphone is started. This opt-in ends when you stop it, sign out, change server or the service disconnects; it does not restart after boot."
        const val ACCESSIBILITY = "Review the AI Shuffle app-control service in Android. Enabling that service does not start app control; return here to opt in."
        const val APPS = "Only installed non-system launcher apps are listed. Browsers and known banking, payment, password and security apps are excluded. Select only ordinary content apps you trust; screen text is checked again before every action."
        val STANDARD_FACTS = listOf(STANDARD, CONFIRMED, VOICE)
        val APP_FACTS = listOf(APP_CONTROL, BLOCKED, WHILE_AWAY, ACCESSIBILITY, APPS)
    }
}
