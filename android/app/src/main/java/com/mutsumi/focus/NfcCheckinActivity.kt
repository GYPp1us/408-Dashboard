package com.mutsumi.focus

import android.app.Activity
import android.os.Build
import android.os.Bundle

/**
 * Invisible zero-animation NFC trampoline.
 * Receives mutsumi://nfc/<token> NDEF intents, hands token + hardware UID straight to FocusService
 * for pure Atomic Island confirmation, and finishes immediately without entering the app UI.
 */
class NfcCheckinActivity : Activity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val token = NfcCheckinCodec.extractToken(intent)
        val uid = NfcCheckinCodec.formatUid(NfcCheckinCodec.extractTag(intent)?.id)
        if (!token.isNullOrBlank()) {
            FocusService.triggerNfcCheckin(applicationContext, token, uid)
        }
        finish()
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
            overrideActivityTransition(OVERRIDE_TRANSITION_OPEN, 0, 0)
            overrideActivityTransition(OVERRIDE_TRANSITION_CLOSE, 0, 0)
        } else {
            @Suppress("DEPRECATION")
            overridePendingTransition(0, 0)
        }
    }
}
