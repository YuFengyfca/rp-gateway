package com.callagent.gateway.rtp;
import org.junit.Test;
import static org.junit.Assert.*;
import java.io.IOException;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;

public class AudioMuteStateReaderTest {
    @Test public void consecutiveCompletedReadsDoNotLookLikeHungWorkers() throws Exception {
        for(int i=0;i<100;i++){final boolean expected=i%2==0;assertEquals(expected,AudioMuteStateReader.readTask(()->expected,500));}
    }
    @Test public void unavailableAndRealFailuresRemainDistinct() throws Exception {
        try{AudioMuteStateReader.readTask(()->{throw new AudioMuteStateReader.Unavailable(new SecurityException());},500);fail();}
        catch(AudioMuteStateReader.Unavailable expected){}
        try{AudioMuteStateReader.readTask(()->{throw new IOException("real metadata failure");},500);fail();}
        catch(IOException expected){assertEquals("real metadata failure",expected.getMessage());}
        assertFalse(AudioMuteStateReader.readTask(()->false,500));
    }
    @Test public void timedOutUninterruptibleReadCannotAccumulateMoreWorkers() throws Exception {
        CountDownLatch release=new CountDownLatch(1),done=new CountDownLatch(1);AtomicInteger calls=new AtomicInteger();
        try{
            try{AudioMuteStateReader.readTask(()->{calls.incrementAndGet();try{while(true){try{release.await();break;}catch(InterruptedException ignored){}}return true;}finally{done.countDown();}},50);fail();}
            catch(IOException expected){assertTrue(expected.getMessage().contains("timed out"));}
            for(int i=0;i<20;i++)try{AudioMuteStateReader.readTask(()->{calls.incrementAndGet();return false;},50);fail();}
            catch(IOException expected){assertTrue(expected.getMessage().contains("still pending"));}
            assertEquals(1,calls.get());
        }finally{release.countDown();assertTrue(done.await(1,TimeUnit.SECONDS));}
        long until=System.nanoTime()+1_000_000_000L;boolean recovered=false;
        while(System.nanoTime()<until&&!recovered){try{recovered=AudioMuteStateReader.readTask(()->true,500);}catch(IOException pending){Thread.sleep(1);}}
        assertTrue(recovered);
    }
    @Test public void invalidDeadlineStartsNothing() throws Exception {
        AtomicInteger calls=new AtomicInteger();
        for(long deadline:new long[]{0,-1,2501})try{AudioMuteStateReader.readTask(()->{calls.incrementAndGet();return false;},deadline);fail();}
        catch(IllegalArgumentException expected){}
        assertEquals(0,calls.get());
    }
}
