package com.callagent.gateway.sms

import android.content.Context
import android.content.ContentValues
import android.database.sqlite.SQLiteDatabase
import android.database.sqlite.SQLiteOpenHelper
import org.json.JSONObject
import org.json.JSONArray
import java.util.UUID

/** Independent owner HTTPS outbox. Claims survive a crash and are never
 * automatically dispatched twice. Retained identities reject delayed replays. */
object OwnerSmsOutbox {
    private class Db(context: Context): SQLiteOpenHelper(context,"owner_sms.db",null,1) {
        override fun onConfigure(db: SQLiteDatabase) { db.execSQL("PRAGMA synchronous=FULL") }
        override fun onCreate(db: SQLiteDatabase) {
            db.execSQL("CREATE TABLE outgoing(id TEXT PRIMARY KEY,payload TEXT NOT NULL,state TEXT NOT NULL,revision INTEGER NOT NULL,acked INTEGER NOT NULL,sub_id INTEGER NOT NULL,parts INTEGER NOT NULL,claimed INTEGER NOT NULL)")
            db.execSQL("CREATE TABLE receipts(id TEXT NOT NULL,kind TEXT NOT NULL,part INTEGER NOT NULL,code INTEGER NOT NULL,PRIMARY KEY(id,kind,part))")
        }
        override fun onUpgrade(db: SQLiteDatabase,oldVersion:Int,newVersion:Int) { error("Unknown owner SMS schema") }
    }
    private fun <T> transaction(context:Context,block:(SQLiteDatabase)->T):T {
        val helper=Db(context.applicationContext)
        try {
            val db=helper.writableDatabase;db.beginTransaction()
            try {val result=block(db);db.setTransactionSuccessful();return result} finally {db.endTransaction()}
        } finally {helper.close()}
    }
    fun validate(command:JSONObject) {
        check(command.keys().asSequence().toSet()==setOf("id","phone","text","sim","expiresAtMs"))
        check(listOf("id","phone","text").all {command.opt(it) is String})
        val id=command.getString("id");val uuid=UUID.fromString(id);check(uuid.toString()==id&&uuid.version()==4)
        val phone=command.getString("phone");check(phone=="10010"||Regex("\\+[1-9][0-9]{6,14}").matches(phone))
        val text=command.getString("text");check(text.length in 1..70&&text.isNotBlank()&&!text.contains('\u0000'))
        check(command.opt("sim") is Int&&command.getInt("sim") in 1..2)
        check((command.opt("expiresAtMs") is Long||command.opt("expiresAtMs") is Int)&&command.getLong("expiresAtMs")>0)
    }
    private fun canonical(value:JSONObject)=JSONObject().apply {
        for(key in listOf("id","phone","text","sim","expiresAtMs"))put(key,value.get(key))
    }.toString()

    @Synchronized fun accept(context:Context,command:JSONObject,subId:Int,now:Long=System.currentTimeMillis()) {
        validate(command);val id=command.getString("id");val payload=canonical(command)
        transaction(context) {db ->
            val exists=db.rawQuery("SELECT payload FROM outgoing WHERE id=?",arrayOf(id)).use {cursor ->
                if(cursor.moveToFirst()){check(cursor.getString(0)==payload){"Owner SMS identity conflict"};true}else false
            }
            if(!exists) {
                val valid=subId>=0&&command.getLong("expiresAtMs")>now&&command.getLong("expiresAtMs")<=now+330000
                db.insertOrThrow("outgoing",null,ContentValues().apply {
                    put("id",id);put("payload",payload);put("state",if(valid)"Processed" else "Failed")
                    put("revision",1);put("acked",0);put("sub_id",subId);put("parts",0);put("claimed",if(valid)0 else 1)
                })
            }
        }
    }
    @Synchronized fun pending(context:Context):List<JSONObject> = transaction(context) {db ->
        val result=ArrayList<JSONObject>()
        db.rawQuery("SELECT payload FROM outgoing WHERE claimed=0 AND state='Processed' ORDER BY rowid LIMIT 20",null).use {c->while(c.moveToNext())result.add(JSONObject(c.getString(0)))}
        result
    }
    @Synchronized fun claim(context:Context,id:String,subId:Int,parts:Int,now:Long=System.currentTimeMillis()):Boolean=transaction(context) {db ->
        check(parts in 1..255)
        val row=db.rawQuery("SELECT payload,sub_id,claimed,state FROM outgoing WHERE id=?",arrayOf(id)).use {c ->
            if(!c.moveToFirst())null else arrayOf(c.getString(0),c.getInt(1),c.getInt(2),c.getString(3))
        }
        if(row==null||row[2]!=0||row[3]!="Processed")false else {
            val valid=subId>=0&&row[1]==subId&&JSONObject(row[0] as String).getLong("expiresAtMs")>now
            db.execSQL("UPDATE outgoing SET state=?,claimed=1,parts=?,revision=revision+1 WHERE id=?",arrayOf(if(valid)"unknown" else "Failed",parts,id))
            valid
        }
    }
    @Synchronized fun reports(context:Context):JSONArray=transaction(context) {db ->
        val rows=JSONArray()
        db.rawQuery("SELECT id,revision,state FROM outgoing WHERE revision>acked ORDER BY rowid LIMIT 50",null).use {c ->
            while(c.moveToNext())rows.put(JSONObject().put("id",c.getString(0)).put("revision",c.getInt(1)).put("state",c.getString(2)))
        };rows
    }
    @Synchronized fun acknowledge(context:Context,id:String,revision:Int) {transaction(context){db ->
        check(revision>0)
        db.execSQL("UPDATE outgoing SET acked=MAX(acked,?) WHERE id=? AND revision>=?",arrayOf(revision,id,revision))
    }}
    /** code0 means confirmed success; repeated callbacks cannot inflate counts. */
    @Synchronized fun receipt(context:Context,id:String,kind:String,part:Int,code:Int) {transaction(context) {db ->
        check(kind in setOf("sent","delivery")&&part>=0)
        val info=db.rawQuery("SELECT parts,claimed,state FROM outgoing WHERE id=?",arrayOf(id)).use {c ->
            if(c.moveToFirst())Triple(c.getInt(0),c.getInt(1),c.getString(2))else null
        }
        if(info==null||info.second!=1||part>=info.first)return@transaction
        db.insertWithOnConflict("receipts",null,ContentValues().apply {put("id",id);put("kind",kind);put("part",part);put("code",code)},SQLiteDatabase.CONFLICT_IGNORE)
        var sent=0;var sentFailed=0;var delivered=0;var deliveryFailed=0
        db.rawQuery("SELECT kind,code FROM receipts WHERE id=?",arrayOf(id)).use {c ->while(c.moveToNext()) {
            if(c.getString(0)=="sent"){sent++;if(c.getInt(1)!=0)sentFailed++}
            else {if(c.getInt(1)==0)delivered++ else deliveryFailed++}
        }}
        val state=when {
            info.third=="Delivered"||delivered==info.first -> "Delivered"
            sentFailed>0||deliveryFailed>0 -> "Failed"
            sent==info.first -> "Sent"
            else -> info.third
        }
        if(state!=info.third)db.execSQL("UPDATE outgoing SET state=?,revision=revision+1 WHERE id=?",arrayOf(state,id))
    }}
}
