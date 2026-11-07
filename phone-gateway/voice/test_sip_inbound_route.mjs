import crypto from "node:crypto";
import tls from "node:tls";

const [remoteUser, remotePassword, gatewayPassword, ownNumber = "+8619057485769"] = process.argv.slice(2);
const gatewayUser = "gsmgateway";
if (!remoteUser || !remotePassword || !gatewayPassword) throw new Error("usage: node test_sip_inbound_route.mjs REMOTE_USER REMOTE_PASSWORD GATEWAY_PASSWORD NUMBER");
const host = "works.caufo.me";
const ws = new WebSocket(`wss://${host}/call/ws`, "sip");
const tcp = tls.connect({ host, port: 5061, servername: host, rejectUnauthorized: false });
let registerSequence = 1, gatewaySequence = 1, gatewayAttempt = 0;
const tag = `t${Date.now()}`;
const remoteCallId = `remote-${Date.now()}@client`, gatewayCallId = `gateway-${Date.now()}@client`;
const branch = () => `z9hG4bK${crypto.randomBytes(8).toString("hex")}`;
const md5 = value => crypto.createHash("md5").update(value).digest("hex");
const timeout = setTimeout(() => { console.error("TIMEOUT"); process.exit(2); }, 18000);

function digest(challenge, method, uri, authUser = remoteUser, authPassword = remotePassword) {
  const realm = challenge.match(/realm="([^"]+)/)?.[1], nonce = challenge.match(/nonce="([^"]+)/)?.[1];
  const qop = challenge.match(/qop="?([^", ]+)/)?.[1];
  if (!realm || !nonce) throw Error("missing digest challenge");
  const nc = "00000001", cnonce = "c0ffee", ha2 = md5(`${method}:${uri}`);
  const response = qop ? md5(`${md5(`${authUser}:${realm}:${authPassword}`)}:${nonce}:${nc}:${cnonce}:${qop}:${ha2}`)
    : md5(`${md5(`${authUser}:${realm}:${authPassword}`)}:${nonce}:${ha2}`);
  return `Digest username="${authUser}", realm="${realm}", nonce="${nonce}", uri="${uri}", response="${response}"${qop ? `, qop=${qop}, nc=${nc}, cnonce="${cnonce}"` : ""}`;
}

function remoteRegister(auth = "") {
  return [`REGISTER sip:${host} SIP/2.0`, `Via: SIP/2.0/WS client.invalid;branch=${branch()};rport`, "Max-Forwards: 70",
    `To: <sip:${remoteUser}@${host}>`, `From: <sip:${remoteUser}@${host}>;tag=${tag}`, `Call-ID: ${remoteCallId}`,
    `CSeq: ${registerSequence++} REGISTER`, `Contact: <sip:${remoteUser}@client.invalid;transport=ws>;expires=120`,
    "Supported: path,gruu,outbound", ...(auth ? [`Authorization: ${auth}`] : []), "Content-Length: 0", "", ""].join("\r\n");
}

const sdp = "v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=gateway-route-test\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\nm=audio 40002 RTP/AVP 0 101\r\na=rtpmap:0 PCMU/8000\r\na=rtpmap:101 telephone-event/8000\r\na=crypto:1 AES_CM_128_HMAC_SHA1_80 inline:YWJjZGVmZ2hpamtsbW5vcHFyc3R1dnd4eXkzNDU2\r\n";
function gatewayInvite(auth = "") {
  const uri = `sip:${ownNumber}@${host}`;
  return [`INVITE ${uri} SIP/2.0`, `Via: SIP/2.0/TLS client.invalid;branch=${branch()};rport`, "Max-Forwards: 70",
    `To: <${uri}>`, `From: <sip:+8613800000000@${host}>;tag=${tag}`, `Call-ID: ${gatewayCallId}`,
    `CSeq: ${gatewaySequence++} INVITE`, `Contact: <sip:gateway@client.invalid;transport=tls>`, "Content-Type: application/sdp",
    ...(auth ? [`Authorization: ${auth}`] : []), `Content-Length: ${Buffer.byteLength(sdp)}`, "", sdp].join("\r\n");
}

function sendGatewayRegister(auth = "") {
  const uri = `sip:${host}:5061`;
  tcp.write([`REGISTER ${uri} SIP/2.0`, `Via: SIP/2.0/TLS client.invalid;branch=${branch()};rport`, "Max-Forwards: 70",
    `To: <sip:${gatewayUser}@${host}>`, `From: <sip:${gatewayUser}@${host}>;tag=${tag}`, `Call-ID: gateway-reg-${Date.now()}@client`,
    `CSeq: ${gatewaySequence++} REGISTER`, `Contact: <sip:${gatewayUser}@client.invalid;transport=tls>;expires=120`,
    ...(auth ? [`Authorization: ${auth}`] : []), "Content-Length: 0", "", ""].join("\r\n"));
}

let gatewayBuffer = "";
tcp.on("secureConnect", () => sendGatewayRegister());
tcp.on("data", chunk => {
  gatewayBuffer += chunk.toString();
  while (gatewayBuffer.includes("\r\n\r\n")) {
    const end = gatewayBuffer.indexOf("\r\n\r\n") + 4, message = gatewayBuffer.slice(0, end);
    gatewayBuffer = gatewayBuffer.slice(end);
    const first = message.split(/\r?\n/, 1)[0];
    console.log(`TLS ${first}`);
    if (first.includes("401")) {
      const challenge = message.match(/^WWW-Authenticate:\s*(.*)$/mi)?.[1];
      if (++gatewayAttempt > 2) { console.error("GATEWAY_AUTH_FAILED"); process.exit(1); }
      if (gatewayAttempt === 1) sendGatewayRegister(digest(challenge, "REGISTER", `sip:${host}:5061`, gatewayUser, gatewayPassword));
      else tcp.write(gatewayInvite(digest(challenge, "INVITE", `sip:${ownNumber}@${host}`, gatewayUser, gatewayPassword)));
    } else if (first.includes("200") && message.includes("REGISTER")) {
      tcp.write(gatewayInvite());
    }
  }
});
tcp.on("error", () => { clearTimeout(timeout); console.error("TLS_ERROR"); process.exit(1); });

ws.onopen = () => ws.send(remoteRegister());
ws.onmessage = event => {
  const message = String(event.data), first = message.split(/\r?\n/, 1)[0];
  console.log(`WS ${first}`);
  if (first.includes("401")) {
    const challenge = message.match(/^WWW-Authenticate:\s*(.*)$/mi)?.[1];
    ws.send(remoteRegister(digest(challenge, "REGISTER", `sip:${host}`, remoteUser, remotePassword)));
  } else if (first.includes("INVITE")) {
    clearTimeout(timeout); ws.close(); tcp.destroy(); console.log("SIP_INBOUND_ROUTE_REACHED"); process.exit(0);
  }
};
ws.onerror = () => { clearTimeout(timeout); console.error("WS_ERROR"); process.exit(1); };
