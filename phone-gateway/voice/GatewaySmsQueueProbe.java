/** Synthetic isolated Context + real Android SQLite + candidate SmsStore.
 * Shell UID only; never opens the installed app database, telephony or network. */
import android.content.*;
import android.database.DatabaseErrorHandler;
import android.database.sqlite.SQLiteDatabase;
import org.json.*;
import java.io.*;
import java.lang.reflect.*;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.util.*;
import java.util.concurrent.*;

public final class GatewaySmsQueueProbe {
  static Object store; static Class<?> message;
  static final class FixtureContext extends ContextWrapper {
    final File root; final Map<String,String> legacy=new HashMap<>(); boolean cleanupFails;
    FixtureContext(File root){super(null);this.root=root;}
    public Context getApplicationContext(){return this;}
    public String getPackageName(){return "queue.probe.isolated";}
    public File getDatabasePath(String name){return new File(root,name);}
    public SQLiteDatabase openOrCreateDatabase(String name,int mode,SQLiteDatabase.CursorFactory factory){return openOrCreateDatabase(name,mode,factory,null);}
    public SQLiteDatabase openOrCreateDatabase(String name,int mode,SQLiteDatabase.CursorFactory factory,DatabaseErrorHandler handler){return SQLiteDatabase.openDatabase(getDatabasePath(name).getAbsolutePath(),factory,SQLiteDatabase.CREATE_IF_NECESSARY,handler);}
    public SharedPreferences getSharedPreferences(String name,int mode){
      if(!name.equals("sms_queue"))throw new AssertionError("Unexpected preferences");
      return (SharedPreferences)Proxy.newProxyInstance(SharedPreferences.class.getClassLoader(),new Class[]{SharedPreferences.class},(p,m,a)->{
        if(m.getName().equals("getString"))return legacy.containsKey(a[0])?legacy.get(a[0]):a[1];
        if(m.getName().equals("edit")){
          Set<String> removed=new HashSet<>();
          return Proxy.newProxyInstance(SharedPreferences.Editor.class.getClassLoader(),new Class[]{SharedPreferences.Editor.class},(e,n,b)->{
            if(n.getName().equals("remove")){removed.add((String)b[0]);return e;}
            if(n.getName().equals("commit")){if(cleanupFails)return false;for(String key:removed)legacy.remove(key);return true;}
            throw new AssertionError("Unexpected preference mutation "+n.getName());
          });
        }
        throw new AssertionError("Unexpected preference read "+m.getName());
      });
    }
  }
  static Object call(String name,Object... args)throws Exception{
    for(Method m:store.getClass().getMethods())if(m.getName().equals(name)&&m.getParameterCount()==args.length){
      try{return m.invoke(store,args);}catch(InvocationTargetException e){throw new Exception("Queue operation failed",e.getCause());}
    }
    throw new AssertionError("Missing method "+name);
  }
  static Object sms(String id,String text)throws Exception{
    return message.getConstructor(String.class,String.class,String.class,String.class,long.class,int.class,int.class,int.class,String.class,int.class)
      .newInstance(id,"SYNTHETIC","",text,1700000000000L,1,1,0,"fixture",0);
  }
  static List<?> pending(FixtureContext c)throws Exception{return (List<?>)call("pending",c);}
  static String id(Object value)throws Exception{return (String)message.getMethod("getId").invoke(value);}
  static JSONObject legacy(String id,String text)throws Exception{return new JSONObject().put("id",id).put("from","SYNTHETIC").put("to","").put("text",text).put("ts",1700000000000L).put("parts",1).put("sub",1).put("slot",0).put("carrier","fixture").put("attempts",0);}
  static void check(boolean ok,String label){if(!ok)throw new AssertionError(label);}
  static Object ownerCall(String name,Object... args)throws Exception {
    Object owner=Class.forName("com.callagent.gateway.sms.OwnerSmsOutbox").getField("INSTANCE").get(null);
    for(Method method:owner.getClass().getMethods())if(method.getName().equals(name)&&method.getParameterCount()==args.length) {
      try{return method.invoke(owner,args);}catch(InvocationTargetException e){throw new Exception("Owner queue failed",e.getCause());}
    }
    throw new AssertionError("Owner method absent");
  }
  static JSONObject command(String id)throws Exception{return new JSONObject().put("id",id).put("phone","10010").put("text","owner-fixture").put("sim",2).put("expiresAtMs",1700000300000L);}
  static void ownerProbe(FixtureContext context,boolean reopen)throws Exception {
    String first="00000000-0000-4000-8000-000000000001",second="00000000-0000-4000-8000-000000000002";
    if(reopen) {
      android.database.sqlite.SQLiteDatabase db=SQLiteDatabase.openDatabase(context.getDatabasePath("owner_sms.db").getAbsolutePath(),null,SQLiteDatabase.OPEN_READONLY);
      try(android.database.Cursor c=db.rawQuery("SELECT COUNT(*) FROM outgoing",null)){check(c.moveToFirst()&&c.getInt(0)==212,"Owner backlog lost across reopen");}finally{db.close();}
      return;
    }
    JSONObject a=command(first);ownerCall("accept",context,a,11,1700000000000L);ownerCall("accept",context,a,11,1700000000000L);
    boolean conflict=false;try{ownerCall("accept",context,command(first).put("text","different"),11,1700000000000L);}catch(Exception expected){conflict=true;}
    check(conflict,"Owner conflict not rejected");
    check(!(Boolean)ownerCall("claim",context,first,12,1,1700000000000L),"Wrong SIM claim accepted");
    ownerCall("accept",context,command(second),11,1700000000000L);
    check((Boolean)ownerCall("claim",context,second,11,2,1700000000000L),"First owner claim failed");
    check(!(Boolean)ownerCall("claim",context,second,11,2,1700000000000L),"Owner message claimed twice");
    ownerCall("receipt",context,second,"sent",0,0);ownerCall("receipt",context,second,"sent",0,0);
    JSONArray reports=(JSONArray)ownerCall("reports",context);String current="";int revision=0;
    for(int i=0;i<reports.length();i++)if(reports.getJSONObject(i).getString("id").equals(second)){current=reports.getJSONObject(i).getString("state");revision=reports.getJSONObject(i).getInt("revision");}
    check(current.equals("unknown"),"Duplicate part inflated sent count");ownerCall("acknowledge",context,second,revision);
    ownerCall("receipt",context,second,"sent",1,0);ownerCall("acknowledge",context,second,revision);
    reports=(JSONArray)ownerCall("reports",context);check(reports.toString().contains("Sent"),"Late ack hid newer report");
    ownerCall("receipt",context,second,"delivery",0,0);ownerCall("receipt",context,second,"delivery",1,0);
    check(((JSONArray)ownerCall("reports",context)).toString().contains("Delivered"),"Delivery incomplete");
    for(int i=0;i<210;i++)ownerCall("accept",context,command(UUID.randomUUID().toString()),11,1700000000000L);
    check(((List<?>)ownerCall("pending",context)).size()==20,"Owner batch limit ignored");
    check(!(Boolean)ownerCall("claim",context,second,11,2,1700000000000L),"Finished identity resurrected");
  }
  public static void main(String[] args)throws Exception{
    File root=new File(args[0]);check(root.isDirectory(),"Isolated root absent");
    store=Class.forName("com.callagent.gateway.sms.SmsStore").getField("INSTANCE").get(null);
    message=Class.forName("com.callagent.gateway.sms.PendingSms");FixtureContext c=new FixtureContext(root);
    ownerProbe(c,args.length>1&&args[1].equals("--reopen"));
    if(args.length==1){
      SQLiteDatabase old=SQLiteDatabase.openDatabase(c.getDatabasePath("sms_queue.db").getAbsolutePath(),null,SQLiteDatabase.CREATE_IF_NECESSARY);
      old.execSQL("CREATE TABLE pending(seq INTEGER PRIMARY KEY AUTOINCREMENT,id TEXT NOT NULL UNIQUE,payload TEXT NOT NULL)");
      old.execSQL("CREATE TABLE legacy_ids(id TEXT PRIMARY KEY,digest TEXT NOT NULL)");old.setVersion(1);old.close();
    }
    if(args.length>1&&args[1].equals("--reopen")){
      List<String> actual=new ArrayList<>();for(Object row:pending(c))actual.add(id(row));Collections.sort(actual);
      String expected=new String(Files.readAllBytes(new File(root,"expected.json").toPath()),StandardCharsets.UTF_8);
      check(new JSONArray(actual).toString().equals(expected),"Across-process queue changed");
      System.out.println("{\"success\":true,\"acrossProcessReopen\":true,\"retained\":"+actual.size()+",\"smsSent\":false}");return;
    }
    String a=UUID.randomUUID().toString(),b=UUID.randomUUID().toString(),d=UUID.randomUUID().toString();
    c.legacy.put("pending",new JSONArray().put(legacy(a,"legacy-a")).toString());c.cleanupFails=true;
    check(pending(c).size()==1,"Legacy import missing");call("remove",c,a);
    check(pending(c).isEmpty()&&c.legacy.containsKey("pending"),"Stale preferences resurrected receipt");
    c.cleanupFails=false;c.legacy.put("pending",new JSONArray().put(legacy(a,"legacy-a")).put(legacy(b,"legacy-b")).toString());
    check(pending(c).size()==1&&id(pending(c).get(0)).equals(b),"Rollback append import wrong");call("remove",c,b);
    c.legacy.put("pending",new JSONArray().put(legacy(d,"legacy-d")).put(new JSONObject()).toString());
    boolean rejected=false;try{pending(c);}catch(Exception expected){rejected=true;}check(rejected&&c.legacy.containsKey("pending"),"Malformed migration accepted");
    c.legacy.remove("pending");check(pending(c).isEmpty(),"Migration partially committed");
    call("add",c,sms(d,"retained"));call("markAttempt",c,d);call("add",c,sms(d,"retained"));
    check(pending(c).size()==1&&(Integer)message.getMethod("getAttempts").invoke(pending(c).get(0))==1,"Idempotent add reset attempt");
    rejected=false;try{call("add",c,sms(d,"different"));}catch(Exception expected){rejected=true;}check(rejected&&pending(c).size()==1,"Identity conflict overwritten");call("remove",c,d);
    List<String> ids=new ArrayList<>();for(int i=0;i<260;i++){String next=UUID.randomUUID().toString();ids.add(next);call("add",c,sms(next,"row-"+i));}
    List<?> batch=pending(c);check(batch.size()==200&&id(batch.get(0)).equals(ids.get(0)),"Oldest messages evicted");
    for(Object row:batch)call("remove",c,id(row));check(pending(c).size()==60&&id(pending(c).get(0)).equals(ids.get(200)),"Batch truncated backlog");
    ExecutorService pool=Executors.newFixedThreadPool(4);List<Future<?>> tasks=new ArrayList<>();
    try{for(int i=0;i<40;i++){final int n=i;tasks.add(pool.submit(()->{try{call("add",c,sms(UUID.randomUUID().toString(),"concurrent-"+n));}catch(Exception e){throw new RuntimeException(e);}}));}for(Future<?> t:tasks)t.get();}finally{pool.shutdown();}
    List<String> expected=new ArrayList<>();for(Object row:pending(c))expected.add(id(row));check(expected.size()==100&&new HashSet<>(expected).size()==100,"Concurrent messages lost");Collections.sort(expected);
    String system=UUID.randomUUID().toString();check((Boolean)call("addSystem",c,13046L,sms(system,"system-fixture")),"System enqueue absent");
    call("remove",c,system);check(!(Boolean)call("addSystem",c,13046L,sms(UUID.randomUUID().toString(),"system-fixture")),"Acknowledged system row resurrected");
    rejected=false;try{call("addSystem",c,13046L,sms(UUID.randomUUID().toString(),"changed"));}catch(Exception conflict){rejected=true;}check(rejected,"System identity content conflict accepted");
    Files.write(new File(root,"expected.json").toPath(),new JSONArray(expected).toString().getBytes(StandardCharsets.UTF_8));
    System.out.println("{\"success\":true,\"inserted\":300,\"firstBatch\":200,\"retained\":100,\"migrationRollback\":true,\"stalePreferencesNoResurrection\":true,\"smsSent\":false}");
  }
}
