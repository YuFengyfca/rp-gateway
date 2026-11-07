package com.callagent.gateway.rtp;

import java.io.File;
import java.io.IOException;
import org.junit.Rule;
import org.junit.Test;
import org.junit.rules.TemporaryFolder;
import static org.junit.Assert.*;

public class QuietOutputLeaseTest {
    @Rule public TemporaryFolder folder = new TemporaryFolder();
    private static final String A = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa";
    private static final String B = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb";
    private static class Audio implements QuietOutputLease.Audio {
        boolean value, failRestore, rejectMute; int writes;
        public boolean muted() { return value; }
        public void mute(boolean next) throws Exception {
            writes++;
            if (!next && failRestore) throw new IOException("service unavailable");
            if (!rejectMute || !next) value = next;
        }
    }
    private static class Identity implements QuietOutputLease.Identity {
        boolean live = true; String process = "boot:100:22";
        public String current() { return process; }
        public boolean alive(String p) { return live && process.equals(p); }
    }
    private QuietOutputLease lease(File file, String owner, Audio audio, Identity pid) {
        return new QuietOutputLease(file, owner, audio, pid);
    }
    @Test public void fullSessionRestoresAndOldCleanupCannotChangeNewCall() throws Exception {
        File file = new File(folder.getRoot(), "state"); Audio audio = new Audio(); Identity pid = new Identity();
        QuietOutputLease first = lease(file,A,audio,pid), next = lease(file,B,audio,pid);
        first.acquire(); assertTrue(audio.value); first.release(); assertFalse(audio.value);
        next.acquire(); first.release(); assertTrue(audio.value); assertTrue(file.isFile());
        next.release(); assertFalse(audio.value); assertFalse(file.exists());
    }
    @Test public void originallyMutedOutputRemainsMuted() throws Exception {
        File file = new File(folder.getRoot(), "state"); Audio audio = new Audio(); audio.value = true;
        QuietOutputLease lease = lease(file,A,audio,new Identity()); lease.acquire(); lease.release();
        assertTrue(audio.value); assertFalse(file.exists());
    }
    @Test public void failedRestoreRetainsJournalAndBlocksNextCallUntilRecovered() throws Exception {
        File file = new File(folder.getRoot(), "state"); Audio audio = new Audio(); Identity pid = new Identity();
        QuietOutputLease first = lease(file,A,audio,pid); first.acquire(); audio.failRestore = true;
        try { first.release(); fail(); } catch (IOException expected) { assertTrue(file.isFile()); }
        try { lease(file,B,audio,pid).acquire(); fail(); } catch (IOException expected) { assertTrue(audio.value); }
        try { first.acquire(); fail(); } catch (IOException expected) { assertTrue(file.isFile()); }
        audio.failRestore = false; first.release(); assertFalse(audio.value); assertFalse(file.exists());
    }
    @Test public void startupRecoversDeadProcessButLeavesLivingOwnerAlone() throws Exception {
        File file = new File(folder.getRoot(), "state"); Audio audio = new Audio(); Identity pid = new Identity();
        lease(file,A,audio,pid).acquire(); QuietOutputLease startup = lease(file,B,audio,pid);
        startup.recoverStale(); assertTrue(audio.value); assertTrue(file.exists());
        pid.live = false; startup.recoverStale(); assertFalse(audio.value); assertFalse(file.exists());
    }
    @Test public void rejectedMuteRestoresOriginalStateWithoutAbandoningJournal() throws Exception {
        File file = new File(folder.getRoot(), "state"); Audio audio = new Audio(); audio.rejectMute = true;
        try { lease(file,A,audio,new Identity()).acquire(); fail(); }
        catch (IOException expected) { assertFalse(audio.value); assertFalse(file.exists()); }
    }
    @Test public void deadOwnerRecoveredBeforeNewSnapshot() throws Exception {
        File file = new File(folder.getRoot(), "state"); Audio audio = new Audio(); Identity old = new Identity();
        lease(file,A,audio,old).acquire(); Identity replacement = new Identity(); replacement.process="boot:101:23";
        QuietOutputLease second = lease(file,B,audio,replacement); second.acquire(); assertTrue(audio.value);
        second.release(); assertFalse(audio.value);
    }
    @Test public void zeroVolumeIsNotEvidenceOfMuteAndInternalMuteIsDistinct() throws Exception {
        assertFalse(QuietOutputLease.parseMuted("- STREAM_VOICE_CALL:\n Muted: false\n Muted Internally: true\n Current: 0\n- STREAM_MUSIC:\n Muted: true\n"));
        assertTrue(QuietOutputLease.parseMuted("- STREAM_VOICE_CALL:\n Muted: true\n Current: 8\n"));
        try { QuietOutputLease.parseMuted("- STREAM_VOICE_CALL:\n Muted Internally: true\n"); fail(); }
        catch (IOException expected) { }
    }
    @Test public void parentDeathClosesOwnerBeforeLateSessionCanMute() throws Exception {
        File file = new File(folder.getRoot(), "state"); Audio audio = new Audio();
        QuietOutputLease lease = lease(file,A,audio,new Identity());
        lease.acquire(); lease.close(); assertFalse(audio.value);
        try { lease.acquire(); fail(); } catch (IOException expected) { assertFalse(audio.value); }
        assertFalse(file.exists());
    }
}
