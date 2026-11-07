/** Runs only pure protocol functions from the candidate APK. No Context,
 * network, SMS, telephony, microphone, or persistent message access. */
import java.lang.reflect.Method;
public final class GatewaySmsProtocolProbe {
  public static void main(String[] args) throws Exception {
    Class<?> type=Class.forName("com.callagent.gateway.sms.GatewaySmsUpload");
    Object target=type.getField("INSTANCE").get(null);
    Method sign=null,confirmed=null;
    for(Method m:type.getDeclaredMethods()){
      if(m.getName().startsWith("signature"))sign=m;
      if(m.getName().startsWith("confirmed"))confirmed=m;
    }
    if(sign==null||confirmed==null)throw new AssertionError("Protocol methods absent");
    String key=new String(new char[43]).replace('\0','A');
    String actual=(String)sign.invoke(target,key,1792919000L,"{\"fixture\":\"hello\"}".getBytes("UTF-8"));
    if(!actual.equals("cae7b64d01563c827a9d861439ae7ee94445cb32664a5f9807b1e0af721775d6"))throw new AssertionError("Cross-runtime MAC mismatch");
    String id="00000000-0000-4000-8000-000000000001";
    String valid="{\"version\":1,\"gateway\":\"xiaomi-gateway\",\"id\":\""+id+"\",\"stored\":true}";
    String[] values={valid,valid.replace("true","false"),valid.replace("true","\"true\""),valid.replace("xiaomi-gateway","gsmgateway"),valid.replace(id,"different"),valid.replace("\"version\":1","\"version\":\"1\""),"{}","not-json"};
    for(int i=0;i<values.length;i++)if(((Boolean)confirmed.invoke(target,values[i],id))!=(i==0))throw new AssertionError("Receipt case "+i+" failed");
    System.out.println("{\"success\":true,\"signatureChecks\":1,\"receiptChecks\":8,\"networkOpened\":false,\"smsSent\":false}");
  }
}
