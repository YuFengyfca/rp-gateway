/** Actual app-UID TLS/authentication negative probe. No SMS is created.
 * Reads only the separately supplied intake key from stdin; submits an invalid
 * empty envelope. Success requires authenticated validation rejection (400),
 * never a receipt. Does not open app preferences, telephony or message storage. */
import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.lang.reflect.Method;
import java.net.URL;
import javax.net.ssl.HttpsURLConnection;

public final class GatewaySmsTransportProbe {
  public static void main(String[] args) throws Exception {
    String key=new BufferedReader(new InputStreamReader(System.in,"UTF-8")).readLine();
    if(key==null||!key.matches("[A-Za-z0-9_-]{43,128}"))throw new AssertionError("Missing private key");
    Class<?> type=Class.forName("com.callagent.gateway.sms.GatewaySmsUpload");
    Object target=type.getField("INSTANCE").get(null);Method sign=null;
    for(Method method:type.getDeclaredMethods())if(method.getName().startsWith("signature"))sign=method;
    if(sign==null)throw new AssertionError("Production signer missing");
    byte[] raw="{}".getBytes("UTF-8");long timestamp=System.currentTimeMillis()/1000;
    String authorization="GatewaySMS xiaomi-gateway:"+timestamp+":"+sign.invoke(target,key,timestamp,raw);
    HttpsURLConnection connection=(HttpsURLConnection)new URL("https://works.caufo.me/sms/api/gateway-incoming").openConnection();
    try {
      connection.setInstanceFollowRedirects(false);connection.setConnectTimeout(8000);connection.setReadTimeout(8000);
      connection.setRequestMethod("POST");connection.setDoOutput(true);connection.setFixedLengthStreamingMode(raw.length);
      connection.setRequestProperty("Content-Type","application/json");connection.setRequestProperty("Authorization",authorization);
      try(java.io.OutputStream output=connection.getOutputStream()){output.write(raw);}
      if(connection.getResponseCode()!=400)throw new AssertionError("Expected authenticated empty-envelope rejection");
      try(java.io.InputStream input=connection.getErrorStream()){while(input.read()!=-1){}}
      System.out.println("{\"success\":true,\"appUid\":"+android.os.Process.myUid()+",\"tlsVerified\":true,\"authenticatedInvalidEnvelopeStatus\":400,\"smsStored\":false,\"smsSent\":false}");
    } finally {connection.disconnect();}
  }
}
