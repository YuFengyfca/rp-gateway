package com.callagent.gateway.sms

import android.content.Context
import android.content.Intent
import android.content.BroadcastReceiver
import android.content.pm.PackageManager
import android.app.PendingIntent
import android.net.Uri
import android.telephony.SmsManager
import android.telephony.SmsMessage
import android.telephony.SubscriptionManager
import android.util.Log
import org.json.JSONObject
import org.json.JSONArray
import java.net.URL
import javax.net.ssl.HttpsURLConnection
import java.util.concurrent.atomic.AtomicBoolean
import kotlin.concurrent.thread

/** One owner-specific network worker per foreground-service lifetime. Nothing
 * executes before a TLS authenticated response has passed envelope validation. */
class OwnerSmsSync(private val context:Context,private val key:String) {
    private val stopped=AtomicBoolean(false)
    @Volatile private var worker:Thread?=null
    @Volatile private var connection:OwnerHttps.Exchange?=null
    @Volatile var lastHttpStatus=0; private set
    @Volatile var lastSuccessAtMs=0L; private set
    @Volatile var lastErrorClass=""; private set
    @Volatile private var phase="starting"
    private fun persistStatus() {
        val file=android.util.AtomicFile(java.io.File(context.filesDir,"owner-sms-status.json"))
        var output:java.io.FileOutputStream?=null
        try {
            output=file.startWrite();output.write(JSONObject().put("phase",phase).put("httpStatus",lastHttpStatus)
                .put("successAtMs",lastSuccessAtMs).put("errorClass",lastErrorClass)
                .put("observedAtMs",android.os.SystemClock.elapsedRealtime()).toString().toByteArray(Charsets.UTF_8));file.finishWrite(output)
        } catch(_:Exception) {output?.let {file.failWrite(it)}}
    }
    fun start() {check(worker==null);worker=thread(name="owner-sms-sync") {
        while(!stopped.get()) {
            try {cycle()} catch(error:Exception) {
                val causes=generateSequence(error as Throwable){it.cause}.take(8).toList()
                val errno=causes.filterIsInstance<android.system.ErrnoException>().firstOrNull()?.errno
                val known=listOf("EPERM","EACCES","Connection reset","Permission denied","Operation not permitted","Network is unreachable","No route to host","Broken pipe","Socket closed","Too many open files","Connection refused","Connection abort")
                val category=known.firstOrNull {label->causes.any {it.message?.contains(label,ignoreCase=true)==true}}?:"unclassified"
                lastErrorClass="${error.javaClass.simpleName}:$category:${errno?:0}"
                Log.w("OwnerSmsSync","Sync deferred at $phase: $lastErrorClass")
            }
            persistStatus()
            try {Thread.sleep(5000)} catch(_:InterruptedException) {break}
        }
    }}
    fun stop() {stopped.set(true);runCatching {connection?.close()};worker?.interrupt()}
    @Suppress("MissingPermission")
    private fun subscriptions() = context.getSystemService(SubscriptionManager::class.java)
        ?.activeSubscriptionInfoList.orEmpty().filter {it.simSlotIndex in 0..1}
    private fun subscription(slot:Int):Int {
        val matching=subscriptions().filter {it.simSlotIndex==slot-1}
        return if(matching.size==1)matching.single().subscriptionId else -1
    }
    private fun cycle() {
        phase="read-queue"
        val received=runCatching {OwnerSmsInbox.ingest(context)}.getOrElse {Log.w("OwnerSmsInbox","Provider scan deferred: ${it.javaClass.simpleName}");0}
        if(received>0||SmsStore.pending(context).isNotEmpty())com.callagent.gateway.service.GatewayService.deliverQueuedSms(context)
        val canSend=context.checkSelfPermission(android.Manifest.permission.SEND_SMS)==PackageManager.PERMISSION_GRANTED
        val slots=if(canSend)subscriptions().map {it.simSlotIndex+1}.distinct().sorted() else emptyList()
        val raw=JSONObject().put("version",1).put("gateway","xiaomi-gateway").put("slots",JSONArray(slots))
            .put("reports",OwnerSmsOutbox.reports(context)).toString().toByteArray(Charsets.UTF_8)
        val timestamp=System.currentTimeMillis()/1000
        val authorization="GatewaySMS xiaomi-gateway:$timestamp:${GatewaySmsUpload.signature(key,timestamp,raw)}"
        val request=OwnerHttps.Exchange("gateway-sync",raw,authorization)
        connection=request
        try {
            if(stopped.get())return
            val reply=request.execute {phase=it};lastHttpStatus=reply.status
            if(lastHttpStatus!=200)return
            phase="decode"
            val bytes=reply.body
            val response=JSONObject(String(bytes,Charsets.UTF_8))
            check(response.opt("version")==1&&response.optString("gateway")=="xiaomi-gateway")
            val commands=response.getJSONArray("commands");val acks=response.getJSONArray("acknowledgements")
            check(commands.length()<=20&&acks.length()<=50)
            for(i in 0 until commands.length())OwnerSmsOutbox.validate(commands.getJSONObject(i))
            if(stopped.get())return
            for(i in 0 until acks.length()) {
                val ack=acks.getJSONObject(i);OwnerSmsOutbox.acknowledge(context,ack.getString("id"),ack.getInt("revision"))
            }
            for(i in 0 until commands.length()) {
                if(stopped.get())return
                val command=commands.getJSONObject(i)
                val permitted=context.checkSelfPermission(android.Manifest.permission.SEND_SMS)==PackageManager.PERMISSION_GRANTED
                OwnerSmsOutbox.accept(context,command,if(permitted)subscription(command.getInt("sim")) else -1)
            }
            lastSuccessAtMs=android.os.SystemClock.elapsedRealtime()
            lastErrorClass=""
            for(command in OwnerSmsOutbox.pending(context)) {
                if(stopped.get())return
                dispatch(command)
            }
            phase="ready"
        } finally {request.close();if(connection===request)connection=null}
    }
    @Suppress("MissingPermission")
    private fun dispatch(command:JSONObject) {
        val id=command.getString("id");val subId=subscription(command.getInt("sim"))
        if(subId<0){OwnerSmsOutbox.claim(context,id,-1,1);return}
        val base=context.getSystemService(SmsManager::class.java)?:error("SMS service absent")
        // An unavailable subscription must fail; never fall back to default.
        val manager=base.createForSubscriptionId(subId);check(manager.subscriptionId==subId)
        val parts=manager.divideMessage(command.getString("text"));check(parts.size in 1..255)
        val sent=ArrayList<PendingIntent>();val delivered=ArrayList<PendingIntent>()
        for(i in parts.indices) {
            sent.add(callback("sent",id,i));delivered.add(callback("delivery",id,i))
        }
        if(stopped.get())return
        if(!OwnerSmsOutbox.claim(context,id,subId,parts.size))return
        try {
            if(com.callagent.gateway.gsm.GsmCallManager.profile.shizukuPcmBridge)
                com.callagent.gateway.rtp.ShizukuPcmRuntime.dispatchSms(context,subId,command.getString("phone"),parts,sent,delivered)
            else manager.sendMultipartTextMessage(command.getString("phone"),null,parts,sent,delivered)
        }
        catch(error:Exception) {Log.w("OwnerSmsSync","Owned SMS dispatch unconfirmed: ${error.javaClass.simpleName}: ${error.message?.take(160)}; automatic redispatch prohibited")}
    }
    private fun callback(kind:String,id:String,part:Int):PendingIntent {
        val intent=Intent(context,OwnerSmsResultReceiver::class.java)
            .setAction("com.callagent.gateway.OWNER_SMS_RESULT")
            .setData(Uri.parse("owner-sms://$kind/$id/$part"))
        return PendingIntent.getBroadcast(context,0,intent,PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_MUTABLE)
    }
}

/** Explicit non-exported callback; the system holds its PendingIntent token. */
class OwnerSmsResultReceiver:BroadcastReceiver() {
    override fun onReceive(context:Context,intent:Intent) {
        if(intent.action!="com.callagent.gateway.OWNER_SMS_RESULT")return
        val data=intent.data?:return
        if(data.scheme!="owner-sms"||data.host !in setOf("sent","delivery")||data.pathSegments.size!=2)return
        val id=data.pathSegments[0];val part=data.pathSegments[1].toIntOrNull()?:return
        val code=if(data.host=="sent") {if(resultCode==android.app.Activity.RESULT_OK)0 else if(resultCode==0)Int.MIN_VALUE else resultCode}
        else {
            val pdu=intent.getByteArrayExtra("pdu")?:return
            val format=intent.getStringExtra("format")?:return
            val status=runCatching {SmsMessage.createFromPdu(pdu,format)?.status}.getOrNull()?:return
            if(format!="3gpp")return // Unverified CDMA status mapping is not delivery proof.
            when {status==0 -> 0;status>=64 -> status;else -> return}
        }
        val completion=goAsync()
        thread(name="owner-sms-result") {try {OwnerSmsOutbox.receipt(context,id,data.host!!,part,code)}
            catch(_:Exception){Log.w("OwnerSmsSync","Receipt persistence failed")}finally{completion.finish()}}
    }
}
