package com.callagent.gateway.rtp;
import java.io.*;
import java.util.*;
import java.util.concurrent.TimeUnit;

/** Read-only target-device comparison. No calls, mute writes, or PCM APIs. */
public final class AudioMuteReadProbe {
    private static boolean external() throws Exception {
        Process child=new ProcessBuilder("/system/bin/dumpsys","-t","2","audio").redirectErrorStream(true).start();
        try {
            ByteArrayOutputStream bytes=new ByteArrayOutputStream();byte[] buffer=new byte[4096];int n;
            while((n=child.getInputStream().read(buffer))>=0){if(bytes.size()+n>1048576)throw new IOException("Dump too large");bytes.write(buffer,0,n);}
            if(!child.waitFor(3,TimeUnit.SECONDS)||child.exitValue()!=0)throw new IOException("dumpsys failed");
            return QuietOutputLease.parseMuted(bytes.toString("UTF-8"));
        } finally {child.destroy();}
    }
    public static void main(String[] args) throws Exception {
        File directory=new File(args[0]);if(!directory.isDirectory())throw new IOException("Owned scratch directory missing");
        long[] direct=new long[3],command=new long[3];Boolean expected=null;
        for(int i=0;i<3;i++) {
            long start=System.nanoTime();boolean first=AudioMuteStateReader.read(directory);direct[i]=(System.nanoTime()-start)/1000000;
            start=System.nanoTime();boolean second=external();command[i]=(System.nanoTime()-start)/1000000;
            if(first!=second||(expected!=null&&expected!=first))throw new AssertionError("Readback changed or disagreed");expected=first;
        }
        if(directory.list().length!=0)throw new AssertionError("Metadata scratch file retained");
        System.out.println("{\"directMs\":"+Arrays.toString(direct)+",\"dumpsysMs\":"+Arrays.toString(command)+",\"sameActualMuteState\":true,\"muted\":"+expected+",\"scratchFilesRetained\":0,\"audioOpened\":false,\"cellularCalls\":0,\"muteWrites\":0}");
    }
}
