package com.callagent.gateway.rtp

import android.content.ComponentName
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.ServiceConnection
import android.content.pm.PackageManager
import android.os.Binder
import android.app.KeyguardManager
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.Parcel
import android.os.SystemClock
import android.util.Log
import androidx.core.content.ContextCompat
import com.callagent.gateway.BuildConfig
import org.json.JSONObject
import rikka.shizuku.Shizuku
import java.io.IOException

/** Owns this APK's Shizuku service. Binder callbacks never wait for audio.
 * Startup/recovery callers wait on their own background thread and recheck
 * ownership before using the returned capability. */
internal object ShizukuPcmRuntime {
    internal class Endpoint(val port: Int, val token: String) {
        override fun toString() = "Authenticated loopback PCM endpoint"
    }
    private val lock = java.lang.Object()
    private val main = Handler(Looper.getMainLooper())
    private val clientLifetime = Binder()
    private var initialized = false
    private lateinit var app: Context
    private lateinit var args: Shizuku.UserServiceArgs
    private var connection: ServiceConnection? = null
    private var bindingSince = 0L
    private var remote: IBinder? = null
    private var enabled = false
    private var requestUi = false
    private var permissionRequested = false
    private var bindDiagnostic = ""

    fun initialize(context: Context) {
        synchronized(lock) {
            if (initialized) return
            app = context.applicationContext
            args = Shizuku.UserServiceArgs(ComponentName(app, TelephonyPcmUserService::class.java))
                .daemon(false).processNameSuffix("telephony_pcm")
                .debuggable(BuildConfig.DEBUG).tag("original-card-pcm")
                .version(BuildConfig.VERSION_CODE)
            initialized = true
        }
        Shizuku.addBinderReceivedListenerSticky {
            synchronized(lock) { lock.notifyAll() }
            requestBind()
            requestPermissionOnMain()
        }
        Shizuku.addBinderDeadListener {
            synchronized(lock) { remote = null; connection = null; lock.notifyAll() }
            Log.w("GatewayPCM", "Shizuku binder disconnected")
        }
        Shizuku.addRequestPermissionResultListener { code, result ->
            if (code == 8371) {
                Log.i("GatewayPCM", "Shizuku permission granted=${result == PackageManager.PERMISSION_GRANTED}")
                synchronized(lock) { lock.notifyAll() }
                if (result == PackageManager.PERMISSION_GRANTED) requestBind()
            }
        }
        // onResume may have run behind the keyguard. Request only after the
        // owner unlocks, rather than losing the pending foreground request.
        ContextCompat.registerReceiver(app, object : BroadcastReceiver() {
            override fun onReceive(context: Context, intent: Intent) {
                if (intent.action == Intent.ACTION_USER_PRESENT) {
                    requestPermissionOnMain()
                    requestBind()
                }
            }
        }, IntentFilter(Intent.ACTION_USER_PRESENT), ContextCompat.RECEIVER_EXPORTED)
    }

    fun requestPermission(context: Context) {
        initialize(context)
        synchronized(lock) { requestUi = true }
        requestPermissionOnMain()
    }

    private fun requestPermissionOnMain() = main.post {
        synchronized(lock) {
            if (!requestUi || permissionRequested || !Shizuku.pingBinder()) return@post
            if (app.getSystemService(KeyguardManager::class.java)?.isDeviceLocked == true) return@post
            if (Shizuku.checkSelfPermission() == PackageManager.PERMISSION_GRANTED) return@post
            permissionRequested = true
        }
        try { Shizuku.requestPermission(8371) }
        catch (_: RuntimeException) { Log.w("GatewayPCM", "Shizuku permission request unavailable") }
    }

    private fun requestBind() = main.post {
        val stale = synchronized(lock) {
            if (connection != null && ((remote != null && remote?.isBinderAlive != true) ||
                    (remote == null && SystemClock.elapsedRealtime() - bindingSince >= 8000))) {
                val old = connection
                remote = null
                connection = null
                old
            } else null
        }
        if (stale != null) {
            try { if (Shizuku.pingBinder()) Shizuku.unbindUserService(args, stale, false) }
            catch (_: RuntimeException) { Log.w("GatewayPCM", "Stale PCM binding release unconfirmed") }
        }
        synchronized(lock) {
            if (!initialized || !enabled || connection != null || !Shizuku.pingBinder()) return@post
            if (Shizuku.checkSelfPermission() != PackageManager.PERMISSION_GRANTED) {
                if (bindDiagnostic != "permission") {
                    bindDiagnostic = "permission"
                    Log.w("GatewayPCM", "Shizuku binder present; API permission not granted by server")
                }
                return@post
            }
            Log.i("GatewayPCM", "Binding owned PCM UserService uid=${Shizuku.getUid()} api=${Shizuku.getVersion()}")
            val created = object : ServiceConnection {
                override fun onServiceConnected(name: ComponentName, service: IBinder) {
                    synchronized(lock) {
                        if (connection !== this || !enabled) return
                        remote = service
                        lock.notifyAll()
                    }
                    Log.i("GatewayPCM", "Owned Shizuku service connected")
                }
                override fun onServiceDisconnected(name: ComponentName) {
                    synchronized(lock) {
                        if (connection !== this) return
                        remote = null
                        connection = null
                        lock.notifyAll()
                    }
                }
            }
            connection = created
            bindingSince = SystemClock.elapsedRealtime()
            created
        }.let { created ->
            try { Shizuku.bindUserService(args, created) }
            catch (error: RuntimeException) {
                synchronized(lock) { if (connection === created) connection = null; lock.notifyAll() }
                Log.e("GatewayPCM", "Owned PCM UserService bind rejected", error)
            }
        }
    }

    fun ensureReady(context: Context, live: () -> Boolean = { true }): Endpoint {
        check(Looper.myLooper() != Looper.getMainLooper()) { "PCM startup cannot block UI" }
        initialize(context)
        synchronized(lock) { enabled = true }
        val deadline = SystemClock.elapsedRealtime() + 6000
        while (live() && SystemClock.elapsedRealtime() < deadline) {
            val binder = synchronized(lock) { remote }
            if (binder != null && binder.isBinderAlive) {
                val json = JSONObject(transact(binder, 1))
                require(json.getInt("version") == 1 && json.getBoolean("alive"))
                require(json.getInt("port") == 7581)
                val token = json.getString("token")
                require(token.matches(Regex("[a-f0-9]{64}")))
                if (live() && synchronized(lock) { enabled && remote === binder })
                    return Endpoint(7581, token)
                throw IOException("PCM startup superseded")
            }
            requestBind()
            synchronized(lock) { if (live()) lock.wait(100) }
        }
        throw IOException("Owned Shizuku PCM service unavailable")
    }

    fun close() {
        val old = synchronized(lock) {
            enabled = false
            val value = connection
            connection = null
            remote = null
            lock.notifyAll()
            value
        }
        if (old != null) main.post {
            try { if (Shizuku.pingBinder()) Shizuku.unbindUserService(args, old, synchronized(lock) { !enabled }) }
            catch (_: RuntimeException) { Log.w("GatewayPCM", "Shizuku unbind could not be confirmed") }
        }
    }

    /** Apply the fixed gateway SMS policy through the already authorized
     * Shizuku user service, without starting the PCM helper process. */
    fun applySmsPolicy(context: Context): String? {
        initialize(context)
        synchronized(lock) { enabled = true }
        val binder = synchronized(lock) { remote }
        if (binder == null || !binder.isBinderAlive) {
            requestBind()
            return null
        }
        return try { transact(binder, 4) }
        catch (error: Exception) {
            Log.w("GatewayPCM", "SMS policy dispatch failed", error)
            null
        }
    }

    fun dispatchSms(context:Context,subscription:Int,recipient:String,parts:ArrayList<String>,
                    sent:ArrayList<android.app.PendingIntent>,delivered:ArrayList<android.app.PendingIntent>) {
        initialize(context)
        val binder=synchronized(lock){remote} ?: throw IOException("Owned SMS service unavailable")
        val data=Parcel.obtain();val reply=Parcel.obtain()
        try {
            data.writeInterfaceToken(TelephonyPcmUserService.DESCRIPTOR)
            data.writeInt(subscription);data.writeString(recipient);data.writeStringList(parts)
            data.writeTypedList(sent);data.writeTypedList(delivered)
            if(!binder.transact(5,data,reply,0))throw IOException("Owned SMS operation unavailable")
            reply.readException()
            if(reply.readString()!="{\"submitted\":true}")throw IOException("Owned SMS submission unconfirmed")
        } finally {reply.recycle();data.recycle()}
    }

    private fun transact(binder: IBinder, code: Int): String {
        val data = Parcel.obtain()
        val reply = Parcel.obtain()
        try {
            data.writeInterfaceToken(TelephonyPcmUserService.DESCRIPTOR)
            if (code == 1) data.writeStrongBinder(clientLifetime)
            if (!binder.transact(code, data, reply, 0)) throw IOException("PCM service rejected operation")
            reply.readException()
            return requireNotNull(reply.readString()).also { require(it.length <= 1024) }
        } finally { reply.recycle(); data.recycle() }
    }
}
