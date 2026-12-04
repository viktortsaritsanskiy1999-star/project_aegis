package com.hai.aegis.wear

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.util.Log
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch

/**
 * Debug-build-only BroadcastReceiver (`src/debug/`, stripped from release builds)
 * enabling screen-off physical testing of Phone -> Watch Wear Data Layer commands
 * while AEGIS is NOT open in the foreground.
 */
class WearDebugCommandReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        if (intent.action != ACTION_SEND_WEAR_COMMAND) return
        val cmdType = intent.getStringExtra("command_type")?.trim().orEmpty()
        if (cmdType.isEmpty()) return
        val cadenceSec = intent.getIntExtra("cadence_seconds", 60)
        val ttlSec = intent.getIntExtra("ttl_seconds", 300)

        val pendingResult = goAsync()
        CoroutineScope(Dispatchers.IO).launch {
            try {
                val res = WearDataLayerClient.sendCommand(
                    context = context.applicationContext,
                    commandType = cmdType,
                    cadenceSeconds = cadenceSec,
                    ttlSeconds = ttlSec,
                )
                Log.i(TAG, "Debug Wear command dispatched: $res")
            } catch (t: Throwable) {
                Log.e(TAG, "Debug Wear command failed: ${t.message}", t)
            } finally {
                pendingResult.finish()
            }
        }
    }

    companion object {
        private const val TAG = "AegisWearDebugCmd"
        const val ACTION_SEND_WEAR_COMMAND = "com.hai.aegis.debug.SEND_WEAR_COMMAND"
    }
}
