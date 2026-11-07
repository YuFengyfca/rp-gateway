package com.callagent.gateway.sms

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.provider.Telephony
import android.telephony.SubscriptionManager
import android.util.Log
import com.callagent.gateway.service.CallLogEntry
import com.callagent.gateway.service.CallLogStore
import com.callagent.gateway.service.GatewayService

/**
 * Incoming SMS on any SIM, on its way to the SIP server.
 *
 * Listens for SMS_RECEIVED rather than SMS_DELIVER: the latter goes only to
 * the default SMS app, while the former reaches any app holding RECEIVE_SMS.
 * The gateway does not need to own the SMS role to forward messages, and not
 * taking it leaves the device's normal messaging untouched.
 */
class SmsReceiver : BroadcastReceiver() {

    override fun onReceive(context: Context, intent: Intent) {
        if (intent.action != Telephony.Sms.Intents.SMS_RECEIVED_ACTION) return
        val parts = try {
            Telephony.Sms.Intents.getMessagesFromIntent(intent)
        } catch (e: Exception) {
            Log.e(TAG, "Cannot parse SMS PDUs: ${e.message}")
            null
        } ?: return
        if (parts.isEmpty()) return

        // A long SMS arrives as several PDUs of one message, in order.
        val sender = parts[0].displayOriginatingAddress ?: parts[0].originatingAddress ?: ""
        val text = parts.joinToString("") { it.displayMessageBody ?: it.messageBody ?: "" }
        val receivedAt = parts[0].timestampMillis

        // Which SIM took it.  Two extra names are in circulation and OEMs
        // disagree about which they set, so try both before giving up.
        val subId = intent.getIntExtra(
            SubscriptionManager.EXTRA_SUBSCRIPTION_INDEX,
            intent.getIntExtra("subscription", SubscriptionManager.INVALID_SUBSCRIPTION_ID)
        )
        val (slot, carrier) = describeSim(context, subId)

        val sms = PendingSms(
            id = SmsStore.newId(),
            from = sender,
            to = "",
            text = text,
            receivedAt = if (receivedAt > 0) receivedAt else System.currentTimeMillis(),
            parts = parts.size,
            subId = subId,
            slot = slot,
            carrier = carrier
        )

        // Written to disk before anything is attempted: this broadcast is the
        // only copy of the message we will ever get.
        // The owner deployment scans the system provider, assigning one stable
        // identity per provider row. Do not independently enqueue its broadcast
        // copy, or one received SMS would become two uploads.
        val ownerInbox = context.getSharedPreferences("gateway", Context.MODE_PRIVATE)
            .getString("user", "") == "xiaomi-gateway"
        if (!ownerInbox) SmsStore.add(context, sms)
        // On arrival, not on forward: the message happened whether or not the
        // server is reachable, and the traffic list is a record of what the
        // gateway saw.
        CallLogStore.addEntry(
            context,
            CallLogEntry(
                direction = "IN",
                number = sender,
                timestamp = sms.receivedAt,
                durationSec = 0,
                type = CallLogStore.TYPE_SMS,
                text = text,
                smsId = sms.id,
                parts = parts.size
            )
        )
        Log.i(TAG, "SMS from $sender (${parts.size} part(s), sub=$subId slot=$slot) queued as ${sms.id}")

        GatewayService.deliverQueuedSms(context)
    }

    /** Only the source slot is needed; never query the SIM's own number. */
    private fun describeSim(context: Context, subId: Int): Pair<Int, String> {
        if (subId == SubscriptionManager.INVALID_SUBSCRIPTION_ID) return -1 to ""
        return try {
            val sm = context.getSystemService(SubscriptionManager::class.java) ?: return -1 to ""
            @Suppress("MissingPermission")
            val info = sm.getActiveSubscriptionInfo(subId) ?: return -1 to ""
            info.simSlotIndex to info.carrierName?.toString().orEmpty()
        } catch (e: Exception) {
            Log.w(TAG, "SMS source slot unavailable")
            -1 to ""
        }
    }

    companion object {
        private const val TAG = "SmsReceiver"
    }
}
