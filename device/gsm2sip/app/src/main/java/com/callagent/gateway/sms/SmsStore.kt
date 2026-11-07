package com.callagent.gateway.sms

import android.content.Context
import android.content.ContentValues
import android.database.sqlite.SQLiteDatabase
import android.database.sqlite.SQLiteOpenHelper
import android.util.Log
import java.security.MessageDigest
import org.json.JSONArray
import org.json.JSONObject
import java.util.UUID

/**
 * One received SMS, on its way to the SIP server.
 *
 * [id] is generated on arrival and travels with the message as X-SMS-Id.  It
 * is the server's idempotency key: a MESSAGE whose response is lost gets sent
 * again, and only the id tells the server the second copy is the same SMS.
 */
data class PendingSms(
    val id: String,
    val from: String,
    val to: String,
    val text: String,
    val receivedAt: Long,
    val parts: Int,
    val subId: Int,
    val slot: Int,
    val carrier: String,
    val attempts: Int = 0
)

/** Durable FIFO. The batch size bounds work, never retained messages.
 * Legacy imports commit before preference cleanup. Imported identities remain
 * after acknowledgement, so stale preferences cannot resurrect sent rows. */
object SmsStore {
    private const val PREFS = "sms_queue"
    private const val KEY = "pending"
    private const val BATCH_SIZE = 200
    private class QueueDb(context: Context) : SQLiteOpenHelper(context, "sms_queue.db", null, 2) {
        override fun onConfigure(db: SQLiteDatabase) { db.execSQL("PRAGMA synchronous=FULL") }
        override fun onCreate(db: SQLiteDatabase) {
            db.execSQL("CREATE TABLE pending (seq INTEGER PRIMARY KEY AUTOINCREMENT,id TEXT NOT NULL UNIQUE,payload TEXT NOT NULL)")
            db.execSQL("CREATE TABLE legacy_ids (id TEXT PRIMARY KEY,digest TEXT NOT NULL)")
            createSystemIds(db)
        }
        override fun onUpgrade(db: SQLiteDatabase, oldVersion: Int, newVersion: Int) {
            check(oldVersion==1&&newVersion==2);createSystemIds(db)
        }
        private fun createSystemIds(db:SQLiteDatabase) {db.execSQL("CREATE TABLE system_ids(provider_id INTEGER NOT NULL,received_ms INTEGER NOT NULL,digest TEXT NOT NULL,queue_id TEXT NOT NULL,PRIMARY KEY(provider_id,received_ms))")}
    }
    private fun insert(db: SQLiteDatabase, sms: PendingSms) {
        db.rawQuery("SELECT payload FROM pending WHERE id=?",arrayOf(sms.id)).use { cursor ->
            if(cursor.moveToFirst()) {
                check(fromJson(JSONObject(cursor.getString(0))).copy(attempts=0)==sms.copy(attempts=0)) { "SMS queue identity conflict" }
                return
            }
        }
        val values=ContentValues().apply { put("id",sms.id);put("payload",toJson(sms).toString()) }
        db.insertOrThrow("pending",null,values)
    }
    private fun <T> transaction(context: Context, block: (SQLiteDatabase)->T): T {
        val preferences=context.getSharedPreferences(PREFS,Context.MODE_PRIVATE)
        val legacy=preferences.getString(KEY,null)
        val helper=QueueDb(context.applicationContext)
        try {
            val db=helper.writableDatabase
            db.beginTransaction()
            val result: T
            try {
                if(legacy!=null) {
                    val rows=JSONArray(legacy)
                    for(i in 0 until rows.length()) {
                        val sms=fromJson(rows.getJSONObject(i))
                        val digest=MessageDigest.getInstance("SHA-256").digest(toJson(sms.copy(attempts=0)).toString().toByteArray(Charsets.UTF_8))
                            .joinToString("") { "%02x".format(it.toInt() and 255) }
                        val imported=db.rawQuery("SELECT digest FROM legacy_ids WHERE id=?",arrayOf(sms.id)).use { cursor ->
                            if(cursor.moveToFirst()) { check(cursor.getString(0)==digest) { "Legacy SMS identity conflict" };true } else false
                        }
                        if(!imported) {
                            insert(db,sms)
                            db.insertOrThrow("legacy_ids",null,ContentValues().apply { put("id",sms.id);put("digest",digest) })
                        }
                    }
                }
                result=block(db)
                db.setTransactionSuccessful()
            } finally { db.endTransaction() }
            if(legacy!=null&&!preferences.edit().remove(KEY).commit())Log.w("SmsStore","Legacy queue cleanup deferred")
            return result
        } finally { helper.close() }
    }
    fun newId(): String = UUID.randomUUID().toString()
    @Synchronized
    fun add(context: Context, sms: PendingSms) { transaction(context) { insert(it,sms) } }
    /** Provider identity and queue insertion commit together. Re-scans after a
     * lost cursor commit cannot recreate an already acknowledged SMS. */
    @Synchronized
    fun addSystem(context:Context,providerId:Long,sms:PendingSms):Boolean=transaction(context) {db ->
        check(providerId>=0)
        val value=JSONObject().put("from",sms.from).put("text",sms.text).put("ts",sms.receivedAt).put("sub",sms.subId).toString()
        val digest=MessageDigest.getInstance("SHA-256").digest(value.toByteArray(Charsets.UTF_8)).joinToString(""){"%02x".format(it.toInt() and 255)}
        val exists=db.rawQuery("SELECT digest FROM system_ids WHERE provider_id=? AND received_ms=?",arrayOf(providerId.toString(),sms.receivedAt.toString())).use {c ->
            if(c.moveToFirst()){check(c.getString(0)==digest){"System SMS content identity conflict"};true}else false
        }
        if(exists)false else {
            insert(db,sms)
            db.insertOrThrow("system_ids",null,ContentValues().apply {put("provider_id",providerId);put("received_ms",sms.receivedAt);put("digest",digest);put("queue_id",sms.id)})
            true
        }
    }
    @Synchronized
    fun pending(context: Context): List<PendingSms> = transaction(context) { db ->
        val result=ArrayList<PendingSms>()
        db.rawQuery("SELECT payload FROM pending ORDER BY seq LIMIT $BATCH_SIZE",null).use { cursor ->
            while(cursor.moveToNext())result.add(fromJson(JSONObject(cursor.getString(0))))
        }
        result
    }
    /** Caller must first validate this message's durable application receipt. */
    @Synchronized
    fun remove(context: Context, id: String) { transaction(context) { it.delete("pending","id=?",arrayOf(id));Unit } }
    @Synchronized
    fun markAttempt(context: Context, id: String) { transaction(context) { db ->
        db.rawQuery("SELECT payload FROM pending WHERE id=?",arrayOf(id)).use { cursor ->
            if(cursor.moveToFirst()) {
                val sms=fromJson(JSONObject(cursor.getString(0)))
                val attempts=(sms.attempts.toLong()+1).coerceAtMost(Int.MAX_VALUE.toLong()).toInt()
                db.update("pending",ContentValues().apply { put("payload",toJson(sms.copy(attempts=attempts)).toString()) },"id=?",arrayOf(id))
            }
        }
    } }

    private fun toJson(s: PendingSms) = JSONObject().apply {
        put("id", s.id)
        put("from", s.from)
        put("to", s.to)
        put("text", s.text)
        put("ts", s.receivedAt)
        put("parts", s.parts)
        put("sub", s.subId)
        put("slot", s.slot)
        put("carrier", s.carrier)
        put("attempts", s.attempts)
    }

    private fun fromJson(o: JSONObject) = PendingSms(
        id = o.getString("id"),
        from = o.optString("from"),
        to = o.optString("to"),
        text = o.optString("text"),
        receivedAt = o.optLong("ts"),
        parts = o.optInt("parts", 1),
        subId = o.optInt("sub", -1),
        slot = o.optInt("slot", -1),
        carrier = o.optString("carrier"),
        attempts = o.optInt("attempts")
    )
}
