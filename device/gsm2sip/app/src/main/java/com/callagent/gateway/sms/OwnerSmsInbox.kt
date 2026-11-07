package com.callagent.gateway.sms

import android.content.Context
import android.content.pm.PackageManager
import android.provider.Telephony
import android.telephony.SubscriptionManager
import android.util.Log
import java.nio.ByteBuffer
import java.security.MessageDigest
import java.util.UUID

/** System provider is the owner deployment's canonical incoming source.
 * A persisted time/id cursor and atomic SmsStore identity mapping tolerate
 * duplicated broadcasts, late startup and process death without duplicates.
 * Initial backfill is limited to the previous48 hours, never a full dump. */
object OwnerSmsInbox {
    @Synchronized
    @Suppress("MissingPermission")
    fun ingest(context:Context):Int {
        if(context.checkSelfPermission(android.Manifest.permission.READ_SMS)!=PackageManager.PERMISSION_GRANTED)return 0
        val preferences=context.getSharedPreferences("owner_sms_inbox",Context.MODE_PRIVATE)
        val id=preferences.getLong("id",-1L)
        val since=System.currentTimeMillis()-172800000L
        val subscriptions=context.getSystemService(SubscriptionManager::class.java)?.activeSubscriptionInfoList.orEmpty()
        val projection=arrayOf("_id","date","address","body","sub_id")
        val selection=if(id<0)"type=1 AND date>=?" else "type=1 AND _id>?"
        var count=0;var examined=0
        val cursor=context.contentResolver.query(Telephony.Sms.Inbox.CONTENT_URI,projection,selection,
            arrayOf((if(id<0)since else id).toString()),"_id ASC")?:return 0
        cursor.use {rows ->while(rows.moveToNext()&&examined<100) {
            examined++
            val providerId=rows.getLong(0);val received=rows.getLong(1)
            val sender=rows.getString(2).orEmpty();val text=rows.getString(3).orEmpty();val subId=if(rows.isNull(4))-1 else rows.getInt(4)
            if(received<=0||sender.isBlank()||text.isBlank()||text.contains('\u0000')) {
                Log.w("OwnerSmsInbox","Unreadable system record retained at source")
            } else {
                val matching=subscriptions.filter {it.subscriptionId==subId}
                val info=matching.singleOrNull()
                val sms=PendingSms(id=providerIdentity(providerId,received),from=sender,to="",text=text,receivedAt=received,
                    parts=0,subId=subId,slot=info?.simSlotIndex?:-1,carrier=info?.carrierName?.toString().orEmpty())
                if(SmsStore.addSystem(context,providerId,sms))count++
            }
            // Never advance past a failed durable enqueue. The repeated row
            // after a crash is deduplicated by addSystem, even after upload.
            check(preferences.edit().putLong("date",received).putLong("id",providerId).commit())
        }}
        return count
    }
    /** Matches recovery imports without exposing sender or body in the ID. */
    internal fun providerIdentity(id:Long,received:Long):String {
        require(id>=0&&received>0)
        val bytes=MessageDigest.getInstance("SHA-256")
            .digest("rp-sms-provider/v1\nxiaomi-gateway\n$id\n$received".toByteArray(Charsets.UTF_8))
        bytes[6]=((bytes[6].toInt() and 15) or 64).toByte()
        bytes[8]=((bytes[8].toInt() and 63) or 128).toByte()
        val buffer=ByteBuffer.wrap(bytes)
        return UUID(buffer.long,buffer.long).toString()
    }
}
