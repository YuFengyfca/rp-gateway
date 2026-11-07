// Bounded filesystem-only timing. Run as the gateway UID; no telephony/audio.
import java.io.File;
import java.io.FileOutputStream;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.StandardCopyOption;
public final class DialHintFileProbe {
 public static void main(String[] args) throws Exception {
  if(args.length!=1 || !args[0].matches("[0-9a-f]{32}"))throw new IllegalArgumentException();
  int uid=(Integer)Class.forName("android.os.Process").getMethod("myUid").invoke(null);
  if(uid!=10145)throw new IllegalStateException("wrong_uid");
  File directory=new File("/data/user/0/com.callagent.gateway/files/dial-hint-bench-"+args[0]);
  if(!directory.mkdir())throw new IllegalStateException("existing_directory");
  byte[] bytes=(args[0]+"\n").getBytes(StandardCharsets.US_ASCII);
  try {
   for(int n=0;n<10;n++)for(boolean sync:new boolean[]{true,false}) {
    File temp=new File(directory,"pending"),target=new File(directory,"ready");
    if(temp.exists()||target.exists())throw new IllegalStateException("collision");
    long begin=System.nanoTime(),written,synced;
    try(FileOutputStream out=new FileOutputStream(temp)) {
     out.write(bytes);written=System.nanoTime();
     if(sync)out.getFD().sync();synced=System.nanoTime();
    }
    Files.move(temp.toPath(),target.toPath(),StandardCopyOption.ATOMIC_MOVE);
    long ended=System.nanoTime();
    if(!java.util.Arrays.equals(Files.readAllBytes(target.toPath()),bytes))throw new IllegalStateException("content");
    if(!target.delete())throw new IllegalStateException("delete");
    System.out.println("{\"sync\":"+sync+",\"writeNs\":"+(written-begin)+",\"syncNs\":"+(synced-written)+",\"closeRenameNs\":"+(ended-synced)+",\"totalNs\":"+(ended-begin)+"}");
   }
  }finally {
   if(new File(directory,"pending").exists()||new File(directory,"ready").exists()||!directory.delete())throw new IllegalStateException("cleanup_unconfirmed");
  }
 }
}
