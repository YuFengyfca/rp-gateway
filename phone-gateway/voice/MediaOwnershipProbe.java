// Read-only regression against the candidate APK's actual orchestrator.
// Does not start the SIP client, register listeners, dial or open audio.
import android.content.Context;
import android.content.ContextWrapper;
import android.content.SharedPreferences;
import android.os.Looper;
import java.lang.reflect.Constructor;
import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.lang.reflect.Proxy;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicReference;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicBoolean;

public final class MediaOwnershipProbe {
    private static final AtomicInteger contextAccesses = new AtomicInteger();
    private static boolean syntheticPreferences;
    private static final AtomicBoolean failOneMetadataRead = new AtomicBoolean();
    private static CountDownLatch metadataEntered, metadataRelease;
    private static final class GuardedContext extends ContextWrapper {
        GuardedContext(Context base) { super(base); }
        private RuntimeException unexpected() {
            contextAccesses.incrementAndGet(); return new IllegalStateException("unexpected_context_access");
        }
        @Override public java.io.File getFilesDir() { throw unexpected(); }
        @Override public SharedPreferences getSharedPreferences(String name, int mode) {
            if (!syntheticPreferences) throw unexpected();
            if (failOneMetadataRead.compareAndSet(true, false)) {
                metadataEntered.countDown();
                try { require(metadataRelease.await(2, TimeUnit.SECONDS)); }
                catch (InterruptedException error) { throw new IllegalStateException(error); }
                throw new IllegalStateException("synthetic_metadata_failure");
            }
            return (SharedPreferences) Proxy.newProxyInstance(SharedPreferences.class.getClassLoader(),
                    new Class<?>[]{SharedPreferences.class}, (proxy, method, args) -> {
                        if (method.getName().equals("getString") && args[0].equals("own_number"))
                            return "+15555550154";
                        throw unexpected();
                    });
        }
        @Override public Object getSystemService(String name) { throw unexpected(); }
    }
    private static final class IsolatedCallService extends android.telecom.InCallService {
        int audioServiceReads;
        @Override public Object getSystemService(String name) { audioServiceReads++; return null; }
    }
    // Unregistered objects have no Telecom adapter or connection. Only stale
    // entry paths may see them; no framework call method is invoked by tests.
    private static Object syntheticCall(Class<?> type) throws Exception {
        Class<?> unsafe = Class.forName("sun.misc.Unsafe");
        Field singleton = unsafe.getDeclaredField("theUnsafe"); singleton.setAccessible(true);
        return unsafe.getMethod("allocateInstance", Class.class).invoke(singleton.get(null), type);
    }
    private static Field field(Class<?> type, String name) throws Exception {
        Field value = type.getDeclaredField(name); value.setAccessible(true); return value;
    }
    private static Method method(Class<?> type, String name, Class<?>... args) throws Exception {
        Method value = type.getDeclaredMethod(name, args); value.setAccessible(true); return value;
    }
    private static void require(boolean value) {
        if (!value) throw new IllegalStateException("ownership_regression");
    }
    private static void checkPrimaryGsmOwnership() throws Exception {
        Class<?> type = Class.forName("com.callagent.gateway.gsm.GsmCallManager");
        Object manager = type.getField("INSTANCE").get(null);
        Object profile = type.getMethod("getProfile").invoke(manager);
        // Any restoration threads in this isolated test must be no-ops.
        require(profile.getClass().getMethod("getMixerRestoreCmd").invoke(profile).equals(""));
        Class<?> callType = Class.forName("android.telecom.Call");
        Object primary = syntheticCall(callType), waiting = syntheticCall(callType), next = syntheticCall(callType);
        Field actualState = field(callType, "mState");
        Field active = field(type, "activeCall"), state = field(type, "activeCallState");
        Field pendingRemoval = field(type, "awaitingRemoval");
        Method added = type.getMethod("onCallAdded", callType, android.telecom.InCallService.class);
        Method changed = type.getMethod("onCallStateChanged", callType, int.class);
        Method removed = type.getMethod("onCallRemoved", callType);
        Class<?> listenerType = Class.forName(type.getName()+"$Listener");
        java.util.List<Object> ended = new java.util.ArrayList<>();
        AtomicInteger incoming = new AtomicInteger();
        Object listener = Proxy.newProxyInstance(listenerType.getClassLoader(), new Class<?>[]{listenerType},
                (proxy, called, values) -> {
                    if (called.getName().equals("onGsmCallEnded")) ended.add(values[0]);
                    if (called.getName().equals("onIncomingGsmCall")) incoming.incrementAndGet();
                    return null;
                });
        IsolatedCallService service = new IsolatedCallService();
        require(active.get(null) == null && pendingRemoval.get(null) == null);
        field(type, "listener").set(null, listener);
        try {
            actualState.setInt(primary, 9); added.invoke(manager, primary, service);
            actualState.setInt(primary, 4); state.setInt(null, 4);
            actualState.setInt(waiting, 2); added.invoke(manager, waiting, service);
            changed.invoke(manager, waiting, 2);
            require(active.get(null) == primary && state.getInt(null) == 4 && incoming.get() == 2);
            actualState.setInt(waiting, 7); changed.invoke(manager, waiting, 7); removed.invoke(manager, waiting);
            require(active.get(null) == primary && state.getInt(null) == 4 && ended.isEmpty());
            require(service.audioServiceReads == 0);
            actualState.setInt(primary, 7); changed.invoke(manager, primary, 7);
            require(active.get(null) == null && pendingRemoval.get(null) == primary);
            require(ended.size() == 1 && ended.get(0) == primary);
            Object volumes = field(type, "bridgeVolumes").get(null);
            Class<?> function0 = Class.forName("kotlin.jvm.functions.Function0");
            Class<?> function1 = Class.forName("kotlin.jvm.functions.Function1");
            Object levels = Class.forName("com.callagent.gateway.gsm.AudioVolumeLease$Levels")
                    .getConstructor(int.class, int.class).newInstance(5, 7);
            Object read = Proxy.newProxyInstance(function0.getClassLoader(), new Class<?>[]{function0},
                    (proxy, called, values) -> levels);
            Method capture = method(volumes.getClass(), "capture", Object.class, function0);
            require((Boolean) capture.invoke(volumes, primary, read));
            service.audioServiceReads = 0;
            actualState.setInt(next, 9); added.invoke(manager, next, service);
            require(active.get(null) == null && pendingRemoval.get(null) == primary);
            require(service.audioServiceReads == 1 && !(Boolean) capture.invoke(volumes, next, read));
            // Repair only this isolated object's fake lease; never use a real
            // AudioManager. A subsequent admission may now complete normally.
            Object discard = Proxy.newProxyInstance(function1.getClassLoader(), new Class<?>[]{function1},
                    (proxy, called, values) -> Class.forName("kotlin.Unit").getField("INSTANCE").get(null));
            require((Boolean) method(volumes.getClass(), "restore", function1).invoke(volumes, discard));
            service.audioServiceReads = 0;
            actualState.setInt(next, 9); added.invoke(manager, next, service);
            // Positive control: an owned cleanup did visit the isolated audio
            // service. No real AudioManager or bound Telecom Phone exists.
            require(service.audioServiceReads == 1 && pendingRemoval.get(null) == null);
            service.audioServiceReads = 0;
            removed.invoke(manager, primary); changed.invoke(manager, waiting, 7);
            require(active.get(null) == next && state.getInt(null) == 9 && service.audioServiceReads == 0);
            removed.invoke(manager, next); removed.invoke(manager, next);
            require(active.get(null) == null && pendingRemoval.get(null) == null);
            require(service.audioServiceReads == 1 && ended.size() == 2 && ended.get(1) == next);
        } finally {
            for (String name : new String[]{"listener", "activeCall", "awaitingRemoval", "endedCall", "inCallService"})
                field(type, name).set(null, null);
        }
    }
    @SuppressWarnings({"unchecked", "rawtypes"})
    private static void checkFinalSipResponse(Object client, Class<?> clientType) throws Exception {
        AtomicInteger queued = new AtomicInteger();
        Object executor = Proxy.newProxyInstance(java.util.concurrent.ExecutorService.class.getClassLoader(),
                new Class<?>[]{java.util.concurrent.ExecutorService.class}, (proxy, called, values) -> {
                    if (called.getName().equals("execute")) { queued.incrementAndGet(); return null; }
                    if (called.getName().equals("isShutdown") || called.getName().equals("isTerminated")) return false;
                    throw new IllegalStateException("unexpected_executor_operation");
                });
        Field sendExecutor = field(clientType, "sendExecutor"); require(sendExecutor.get(client) == null);
        sendExecutor.set(client, executor);
        Class<?> callType = Class.forName("com.callagent.gateway.sip.SipCall");
        Class<? extends Enum> direction = (Class<? extends Enum>) Class.forName(callType.getName()+"$Direction");
        Class<?> messageType = Class.forName("com.callagent.gateway.sip.SipMessage");
        Object parser = messageType.getField("Companion").get(null);
        Constructor<?> constructor = callType.getConstructor(String.class, direction, clientType);
        Method accept = callType.getMethod("accept", int.class);
        Method reject = callType.getMethod("reject", int.class, String.class, String.class);
        Class<?> listenerType = Class.forName(callType.getName()+"$Listener");
        try {
            for (int scenario = 0; scenario < 3; scenario++) {
                String id = "synthetic-final-"+scenario;
                Object call = constructor.newInstance(id, Enum.valueOf(direction, "INBOUND"), client);
                String invite = "INVITE sip:probe@127.0.0.1 SIP/2.0\r\nVia: SIP/2.0/UDP 127.0.0.1:9;branch=z9hG4bKprobe\r\n"+
                        "From: <sip:sender@127.0.0.1>;tag=synthetic\r\nTo: <sip:probe@127.0.0.1>\r\n"+
                        "Call-ID: "+id+"\r\nCSeq: 1 INVITE\r\nContact: <sip:sender@127.0.0.1:9>\r\nContent-Length: 0\r\n\r\n";
                Object message = parser.getClass().getMethod("parse", String.class).invoke(parser, invite);
                require(message != null); field(callType, "originalInvite").set(call, message);
                Object dialogLock = field(callType, "finalResponseLock").get(call);
                AtomicInteger terminated = new AtomicInteger();
                Object listener = Proxy.newProxyInstance(listenerType.getClassLoader(), new Class<?>[]{listenerType},
                        (proxy, called, values) -> {
                            if (called.getName().equals("onCallTerminated")) {
                                require(!Thread.holdsLock(dialogLock)); terminated.incrementAndGet();
                            }
                            return null;
                        });
                field(callType, "listener").set(call, listener); queued.set(0);
                String tag = (String) field(callType, "localTag").get(call);
                if (scenario == 0) {
                    reject.invoke(call, 487, "Request Terminated", tag);
                    require(!(Boolean) accept.invoke(call, 40000));
                    require(queued.get() == 1 && terminated.get() == 1);
                } else if (scenario == 1) {
                    require((Boolean) accept.invoke(call, 40000)); reject.invoke(call, 487, "Request Terminated", tag);
                    require(queued.get() == 1 && terminated.get() == 0);
                    callType.getMethod("hangup").invoke(call);
                    require(!(Boolean) accept.invoke(call, 40000) && queued.get() == 2 && terminated.get() == 1);
                } else {
                    CountDownLatch release = new CountDownLatch(1); AtomicReference<Throwable> failure = new AtomicReference<>();
                    java.util.concurrent.atomic.AtomicBoolean answered = new java.util.concurrent.atomic.AtomicBoolean();
                    Thread answer = new Thread(() -> {
                        try { require(release.await(1, TimeUnit.SECONDS)); answered.set((Boolean) accept.invoke(call, 40000)); }
                        catch (Throwable error) { failure.set(error); }
                    }, "SyntheticAnswerRace");
                    Thread cancel = new Thread(() -> {
                        try { require(release.await(1, TimeUnit.SECONDS)); reject.invoke(call, 487, "Request Terminated", tag); }
                        catch (Throwable error) { failure.set(error); }
                    }, "SyntheticCancelRace");
                    answer.start(); cancel.start(); release.countDown(); answer.join(2000); cancel.join(2000);
                    require(!answer.isAlive() && !cancel.isAlive() && failure.get() == null && queued.get() == 1);
                    require(terminated.get() == (answered.get() ? 0 : 1));
                }
            }
        } finally { sendExecutor.set(client, null); }
    }

    @SuppressWarnings("unchecked")
    private static void checkRequiredSrtp(Class<?> clientType, Constructor<?> clientConstructor) throws Exception {
        Class<?> messageType = Class.forName("com.callagent.gateway.sip.SipMessage");
        Class<?> transportType = Class.forName("com.callagent.gateway.sip.SipTransport");
        Class<?> listenerType = Class.forName(clientType.getName()+"$Listener");
        Class<?> callType = Class.forName("com.callagent.gateway.sip.SipCall");
        Object parser = messageType.getField("Companion").get(null);
        Method incoming = method(clientType, "handleIncomingInvite", messageType, Class.forName("kotlin.Pair"));
        Object address = Class.forName("kotlin.Pair").getConstructor(Object.class, Object.class).newInstance("127.0.0.1", 9);
        String key = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"; // synthetic 30-byte key, never transmitted
        for (int scenario = 0; scenario < 9; scenario++) {
            boolean tls = scenario != 0, enabled = scenario != 1 && scenario != 7;
            boolean plain = scenario == 6 || scenario == 7, accepted = scenario >= 5;
            Object client = clientConstructor.newInstance("srtp-probe", "unused", "127.0.0.1", 9,
                    "127.0.0.1", 0, null, "127.0.0.1", tls, null, true, enabled);
            java.util.List<String> responses = new java.util.ArrayList<>();
            AtomicReference<Object> admitted = new AtomicReference<>();
            Object transport = Proxy.newProxyInstance(transportType.getClassLoader(), new Class<?>[]{transportType},
                    (proxy, called, values) -> {
                        if (called.getName().equals("send")) { responses.add((String) values[0]); return null; }
                        throw new IllegalStateException("unexpected_synthetic_transport_operation");
                    });
            Object executor = Proxy.newProxyInstance(java.util.concurrent.ExecutorService.class.getClassLoader(),
                    new Class<?>[]{java.util.concurrent.ExecutorService.class}, (proxy, called, values) -> {
                        if (called.getName().equals("execute")) { ((Runnable)values[0]).run(); return null; }
                        throw new IllegalStateException("unexpected_synthetic_executor_operation");
                    });
            Object listener = Proxy.newProxyInstance(listenerType.getClassLoader(), new Class<?>[]{listenerType},
                    (proxy, called, values) -> {
                        if (called.getName().equals("onIncomingCall")) { require(admitted.get() == null); admitted.set(values[0]); return null; }
                        throw new IllegalStateException("unexpected_synthetic_listener_operation");
                    });
            field(clientType,"transport").set(client,transport);field(clientType,"sendExecutor").set(client,executor);
            field(clientType,"listener").set(client,listener);
            String crypto = scenario == 2 || scenario == 7 ? "" :
                    "a=crypto:1 "+(scenario == 3 ? "UNKNOWN_SUITE" : "AES_CM_128_HMAC_SHA1_80")+
                    " inline:"+(scenario == 4 ? "invalid" : key)+"\r\n";
            if (scenario == 8) crypto = "a=crypto:1 UNKNOWN_SUITE inline:"+key+"\r\n"+
                    "a=crypto:2 AES_CM_128_HMAC_SHA1_80 inline:"+key+"\r\n";
            String body = "v=0\r\nc=IN IP4 127.0.0.1\r\nm=audio 41000 RTP/"+(plain ? "AVP" : "SAVP")+" 9\r\n"+
                    "a=rtpmap:9 G722/8000\r\n"+crypto;
            String packet = "INVITE sip:probe@127.0.0.1 SIP/2.0\r\nVia: SIP/2.0/TLS 127.0.0.1:9;branch=z9hG4bKsrtpprobe\r\n"+
                    "From: <sip:sender@127.0.0.1>;tag=synthetic\r\nTo: <sip:probe@127.0.0.1>\r\n"+
                    "Call-ID: synthetic-srtp-"+scenario+"\r\nCSeq: 1 INVITE\r\nContact: <sip:sender@127.0.0.1:9>\r\n"+
                    "Content-Type: application/sdp\r\nContent-Length: "+body.length()+"\r\n\r\n"+body;
            try {
                Object message = parser.getClass().getMethod("parse",String.class).invoke(parser,packet);
                incoming.invoke(client,message,address);
                java.util.Map<?,?> dialogs = (java.util.Map<?,?>)field(clientType,"activeCalls").get(client);
                require(responses.size() == (accepted ? 1 : 2));
                require(responses.get(0).startsWith("SIP/2.0 100 "));
                if (!accepted) {
                    require(responses.get(1).startsWith("SIP/2.0 488 ") && dialogs.isEmpty() && admitted.get() == null);
                } else {
                    Object call = admitted.get();require(call != null && dialogs.size() == 1);
                    require((Boolean)callType.getMethod("getSrtpActive").invoke(call) == !plain);
                    require((Boolean)callType.getMethod("accept",int.class).invoke(call,42000));
                    String answer = responses.get(1);require(answer.startsWith("SIP/2.0 200 "));
                    require(answer.contains("m=audio 42000 RTP/"+(plain ? "AVP" : "SAVP")+" 9\r\n"));
                    require(answer.contains("a=crypto:") == !plain);
                    require(!answer.contains("inline:"+key));
                    if (scenario == 8) require(answer.contains("a=crypto:2 AES_CM_128_HMAC_SHA1_80"));
                }
            } finally {
                field(clientType,"transport").set(client,null);field(clientType,"sendExecutor").set(client,null);
                ((java.util.Map<?,?>)field(clientType,"activeCalls").get(client)).clear();
            }
        }
    }

    @SuppressWarnings({"unchecked", "rawtypes"})
    public static void main(String[] args) throws Exception {
        if (args.length != 1 || !args[0].equals("--no-media-check")) throw new IllegalArgumentException();
        if (Looper.getMainLooper() == null) Looper.prepareMainLooper();
        Object thread = Class.forName("android.app.ActivityThread").getMethod("systemMain").invoke(null);
        Context context = new GuardedContext((Context) thread.getClass().getMethod("getSystemContext").invoke(thread));
        Class<?> clientType = Class.forName("com.callagent.gateway.sip.SipClient");
        Constructor<?> constructor = null;
        for (Constructor<?> value : clientType.getConstructors())
            if (value.getParameterTypes().length == 12) constructor = value;
        require(constructor != null);
        Object client = constructor.newInstance("ownership-probe", "unused", "127.0.0.1", 9,
                "127.0.0.1", 0, null, "127.0.0.1", false, null, true, false);
        Class<?> callType = Class.forName("com.callagent.gateway.sip.SipCall");
        Class<? extends Enum> direction = (Class<? extends Enum>) Class.forName(callType.getName()+"$Direction");
        Constructor<?> callConstructor = callType.getConstructor(String.class, direction, clientType);
        Object oldCall = callConstructor.newInstance("owned-old", Enum.valueOf(direction, "OUTBOUND"), client);
        Object newCall = callConstructor.newInstance("owned-new", Enum.valueOf(direction, "OUTBOUND"), client);
        Class<?> type = Class.forName("com.callagent.gateway.bridge.CallOrchestrator");
        Object bridge = type.getConstructor(Context.class, clientType).newInstance(context, client);
        Class<? extends Enum> states = (Class<? extends Enum>) Class.forName(type.getName()+"$BridgeState");
        Object ringing = Enum.valueOf(states, "SIP_RINGING");
        Field active = field(type, "activeSipCall"), generation = field(type, "generation");
        Field state = field(type, "bridgeState"), pending = field(type, "pendingRtpAddr");
        Field session = field(type, "activeRtpSession");
        Method ready = type.getMethod("onRtpReady", callType, String.class, int.class, int.class);
        Method owns = method(type, "ownsMediaStart", callType, long.class);
        Method start = method(type, "startRtp", int.class, String.class, int.class, int.class, callType, long.class);
        try {
            active.set(bridge, newCall); generation.setLong(bridge, 8); state.set(bridge, ringing);
            ready.invoke(bridge, oldCall, "127.0.0.1", 40000, 9);
            require(pending.get(bridge) == null && state.get(bridge) == ringing && session.get(bridge) == null);
            require(!(Boolean) owns.invoke(bridge, oldCall, 8L));
            require(!(Boolean) owns.invoke(bridge, newCall, 7L));
            require((Boolean) owns.invoke(bridge, newCall, 8L));
            // These must reject before root commands, RTP allocation or media.
            require(!(Boolean) start.invoke(bridge, 0, "127.0.0.1", 40000, 9, oldCall, 8L));
            require(!(Boolean) start.invoke(bridge, 0, "127.0.0.1", 40000, 9, newCall, 7L));
            CountDownLatch entered = new CountDownLatch(1);
            AtomicReference<Throwable> failure = new AtomicReference<>();
            Thread delayed;
            synchronized (bridge) {
                active.set(bridge, oldCall);
                delayed = new Thread(() -> {
                    entered.countDown();
                    try { ready.invoke(bridge, oldCall, "127.0.0.1", 40000, 9); }
                    catch (Throwable error) { failure.set(error); }
                }, "OldRtpReadinessProbe");
                delayed.start(); require(entered.await(1, TimeUnit.SECONDS));
                active.set(bridge, newCall); generation.setLong(bridge, 9);
            }
            delayed.join(2000);
            require(!delayed.isAlive() && failure.get() == null);
            require(active.get(bridge) == newCall && pending.get(bridge) == null);
            require(session.get(bridge) == null && state.get(bridge) == ringing);
            Class<?> gsmType = Class.forName("android.telecom.Call");
            Object oldGsm = syntheticCall(gsmType), newGsm = syntheticCall(gsmType);
            Field tracked = field(type, "activeGsmCall");
            Method inbound = method(type, "handleInboundFlow", gsmType, long.class);
            Method inboundOwns = method(type, "ownsInboundStart", gsmType, long.class);
            Object gsmRinging = Enum.valueOf(states, "GSM_RINGING");
            active.set(bridge, null); tracked.set(bridge, newGsm); state.set(bridge, gsmRinging);
            require(!(Boolean) inboundOwns.invoke(bridge, oldGsm, 9L));
            require(!(Boolean) inboundOwns.invoke(bridge, newGsm, 8L));
            require((Boolean) inboundOwns.invoke(bridge, newGsm, 9L));
            inbound.invoke(bridge, oldGsm, 9L);
            inbound.invoke(bridge, newGsm, 8L);
            CountDownLatch queued = new CountDownLatch(1);
            AtomicReference<Throwable> ingressFailure = new AtomicReference<>();
            Thread ingress;
            synchronized (bridge) {
                tracked.set(bridge, oldGsm);
                ingress = new Thread(() -> {
                    queued.countDown();
                    try { inbound.invoke(bridge, oldGsm, 9L); }
                    catch (Throwable error) { ingressFailure.set(error); }
                }, "OldInboundSetupProbe");
                ingress.start(); require(queued.await(1, TimeUnit.SECONDS));
                tracked.set(bridge, newGsm); generation.setLong(bridge, 10);
            }
            ingress.join(2000);
            require(!ingress.isAlive() && ingressFailure.get() == null);
            require(tracked.get(bridge) == newGsm && active.get(bridge) == null);
            require(state.get(bridge) == gsmRinging && field(type, "nativeWarmup").get(bridge) == null);
            require(contextAccesses.get() == 0 && session.get(bridge) == null);
            // Exercise the accepted branch too, with a disconnected SIP
            // transport and a non-started warmup sentinel. This can allocate
            // a temporary local RTP port but cannot load native audio.
            Class<?> factoryType = Class.forName("kotlin.jvm.functions.Function0");
            AtomicInteger factories = new AtomicInteger();
            Object factory = Proxy.newProxyInstance(factoryType.getClassLoader(), new Class<?>[]{factoryType},
                    (proxy, called, values) -> { factories.incrementAndGet(); throw new IllegalStateException("unexpected_warmup"); });
            Object warm = Class.forName("com.callagent.gateway.rtp.PreparedResource")
                    .getConstructor(factoryType).newInstance(factory);
            Field warmup = field(type, "nativeWarmup"); warmup.set(bridge, warm);
            Class<?> manager = Class.forName("com.callagent.gateway.gsm.GsmCallManager");
            Field managerCall = field(manager, "activeCall");
            require(managerCall.get(null) == null);
            Field gsmState = field(gsmType, "mState"); gsmState.setInt(newGsm, 2);
            syntheticPreferences = true; managerCall.set(null, newGsm);
            try {
                inbound.invoke(bridge, newGsm, 10L);
                Object accepted = active.get(bridge);
                require(accepted != null && session.get(bridge) == null);
                require(state.get(bridge) == Enum.valueOf(states, "SIP_CALLING"));
                inbound.invoke(bridge, newGsm, 10L);
                require(active.get(bridge) == accepted);
                java.util.Map<?, ?> dialogs = (java.util.Map<?, ?>) field(clientType, "activeCalls").get(client);
                require(dialogs.size() == 1); dialogs.clear();
                active.set(bridge, null); state.set(bridge, gsmRinging); gsmState.setInt(newGsm, 7);
                inbound.invoke(bridge, newGsm, 10L);
                require(active.get(bridge) == null && state.get(bridge) == gsmRinging);
                require(factories.get() == 0 && warmup.get(bridge) == warm && contextAccesses.get() == 0);
                gsmState.setInt(newGsm, 2);
                metadataEntered = new CountDownLatch(1); metadataRelease = new CountDownLatch(1);
                failOneMetadataRead.set(true);
                AtomicReference<Throwable> metadataFailure = new AtomicReference<>();
                Thread failingWorker = new Thread(() -> {
                    try { inbound.invoke(bridge, newGsm, 10L); }
                    catch (Throwable error) { metadataFailure.set(error); }
                }, "FailedMetadataWorkerProbe");
                failingWorker.start();
                Object surviving;
                try {
                    require(metadataEntered.await(1, TimeUnit.SECONDS));
                    inbound.invoke(bridge, newGsm, 10L);
                    surviving = active.get(bridge); require(surviving != null);
                } finally { metadataRelease.countDown(); }
                failingWorker.join(2000);
                require(!failingWorker.isAlive() && metadataFailure.get() == null);
                require(active.get(bridge) == surviving && state.get(bridge) == Enum.valueOf(states, "SIP_CALLING"));
                require(dialogs.size() == 1 && factories.get() == 0 && contextAccesses.get() == 0);
            } finally {
                managerCall.set(null, null);
                ((java.util.Map<?, ?>) field(clientType, "activeCalls").get(client)).clear();
            }
            checkPrimaryGsmOwnership();
            checkFinalSipResponse(client, clientType);
            checkRequiredSrtp(clientType, constructor);
            System.out.println("{\"oldCallbackRejected\":true,\"oldGenerationRejected\":true,"+
                    "\"deferredCallbackRejected\":true,\"currentCallPreserved\":true,"+
                    "\"obsoleteInboundRejected\":true,\"queuedInboundRejected\":true,\"contextAccesses\":0,"+
                    "\"syntheticInboundStarted\":true,\"duplicateDialogRejected\":true,\"disconnectedInboundRejected\":true,"+
                    "\"metadataFailurePreservedCurrentDialog\":true,\"syntheticSipDialogsCreated\":14,\"syntheticOutboundInvites\":2,\"warmFactoryInvocations\":0,"+
                    "\"waitingCallPreservedPrimary\":true,\"foreignRemovalSkippedAudio\":true,\"lateRemovalPreservedNext\":true,\"ownedCleanupPositiveControl\":true,"+
                    "\"failedCleanupRetainedOwner\":true,"+
                    "\"finalSipResponseSerialized\":true,\"terminatedDialogNotReopened\":true,\"terminationCallbackOutsideDialogLock\":true,"+
                    "\"requiredSrtpRejectedBeforeAdmission\":true,\"srtpOfferScenarios\":9,\"syntheticTransportOnly\":true,"+
                    "\"callsPlaced\":0,\"audioOpened\":false,\"sipClientStarted\":false}");
        } finally {
            ((ScheduledExecutorService) field(type, "timers").get(bridge)).shutdownNow();
        }
    }
}
