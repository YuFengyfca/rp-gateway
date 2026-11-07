package com.callagent.gateway.rtp;

import android.os.IBinder;
import java.io.File;
import java.io.IOException;
import java.io.RandomAccessFile;
import java.lang.reflect.Method;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.Callable;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.FutureTask;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;

/** The same AudioService dump used by dumpsys, without starting a process.
 * Only used by the shell-UID audio helper. The unlinked scratch file contains
 * metadata, never PCM; no dump is retained or logged. One in-flight request
 * per process prevents repeated timeouts from accumulating binder workers. */
final class AudioMuteStateReader {
    static final class Unavailable extends IOException {
        Unavailable(Throwable cause) { super("Direct AudioService dump unavailable", cause); }
    }
    private static final Object LOCK = new Object();
    private static Pending pending;
    private AudioMuteStateReader() { }

    private static final class Pending implements Runnable {
        final FutureTask<Boolean> result;
        final Thread thread;
        Pending(Callable<Boolean> operation) {
            result = new FutureTask<>(operation);
            thread = new Thread(this, "quiet-audio-state");thread.setDaemon(true);
        }
        public void run() {
            try { result.run(); }
            finally { synchronized(LOCK) { if(pending==this)pending=null; } }
        }
    }
    static boolean read(File directory) throws IOException {
        return readTask(() -> dump(directory), 2500);
    }
    static boolean readTask(Callable<Boolean> body, long timeoutMs) throws IOException {
        if(timeoutMs<1||timeoutMs>2500)throw new IllegalArgumentException("Invalid AudioService deadline");
        final Pending operation;
        synchronized(LOCK) {
            if(pending!=null&&pending.result.isDone())pending=null;
            if(pending!=null)throw new IOException("Prior AudioService read still pending");
            operation=new Pending(body);pending=operation;operation.thread.start();
        }
        try { return operation.result.get(timeoutMs,TimeUnit.MILLISECONDS); }
        catch(TimeoutException error) {
            operation.thread.interrupt();
            throw new IOException("AudioService read timed out",error);
        } catch(InterruptedException error) {
            Thread.currentThread().interrupt();throw new IOException("AudioService read cancelled",error);
        } catch(ExecutionException error) {
            Throwable cause=error.getCause();
            if(cause instanceof IOException)throw (IOException)cause;
            throw new IOException("AudioService read failed",cause);
        }
    }
    private static boolean dump(File directory) throws Exception {
        final IBinder service;
        try {
            Class<?> manager=Class.forName("android.os.ServiceManager");
            Method lookup=manager.getMethod("getService",String.class);
            service=(IBinder)lookup.invoke(null,"audio");
            if(service==null)throw new IllegalStateException("AudioService missing");
        } catch(ReflectiveOperationException|RuntimeException error) { throw new Unavailable(error); }
        File scratch=File.createTempFile(".audio-state-",".tmp",directory);
        if(!scratch.setReadable(false,false)||!scratch.setWritable(false,false)||
           !scratch.setReadable(true,true)||!scratch.setWritable(true,true)) {
            scratch.delete();throw new IOException("Private audio scratch permissions unavailable");
        }
        try(RandomAccessFile file=new RandomAccessFile(scratch,"rw")) {
            if(!scratch.delete())throw new IOException("Audio metadata scratch unlink failed");
            service.dump(file.getFD(),new String[0]);
            long length=file.length();
            if(length<=0||length>1048576)throw new IOException("Audio metadata dump size invalid");
            byte[] text=new byte[(int)length];file.seek(0);file.readFully(text);
            return QuietOutputLease.parseMuted(new String(text,StandardCharsets.UTF_8));
        } finally { scratch.delete(); }
    }
}
