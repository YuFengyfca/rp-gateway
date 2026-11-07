import crypto from "node:crypto";

const [user, password, number = "+8619057485769"] = process.argv.slice(2);
if (!user || !password) throw new Error("usage: node test_sip_outbound_route.mjs USER PASSWORD NUMBER");
const host = "works.caufo.me";
const ws = new WebSocket(`wss://${host}/call/ws`, "sip");
let sequence = 1, registerSequence = 1, attempt = 0;
const registerCallId = `reg-${Date.now()}@client`, callId = `call-${Date.now()}@client`;
const tag = `t${Date.now()}`;
const branch = () => `z9hG4bK${crypto.randomBytes(8).toString("hex")}`;
const md5 = value => crypto.createHash("md5").update(value).digest("hex");
function digest(challenge, method, uri) {
  const realm = challenge.match(/realm="([^"]+)/)?.[1];
  const nonce = challenge.match(/nonce="([^"]+)/)?.[1];
  const qop = challenge.match(/qop="?([^", ]+)/)?.[1];
  if (!realm || !nonce) throw Error("missing digest challenge");
  const nc = "00000001", cnonce = "c0ffee";
  const ha2 = md5(`${method}:${uri}`);
  const response = qop ? md5(`${md5(`${user}:${realm}:${password}`)}:${nonce}:${nc}:${cnonce}:${qop}:${ha2}`)
    : md5(`${md5(`${user}:${realm}:${password}`)}:${nonce}:${ha2}`);
  return `Digest username="${user}", realm="${realm}", nonce="${nonce}", uri="${uri}", response="${response}"${qop ? `, qop=${qop}, nc=${nc}, cnonce="${cnonce}"` : ""}`;
}
function register(auth = "") {
  return [`REGISTER sip:${host} SIP/2.0`, `Via: SIP/2.0/WS client.invalid;branch=${branch()};rport`, "Max-Forwards: 70",
    `To: <sip:${user}@${host}>`, `From: <sip:${user}@${host}>;tag=${tag}`, `Call-ID: ${registerCallId}`,
    `CSeq: ${registerSequence++} REGISTER`, `Contact: <sip:${user}@client.invalid;transport=ws>;expires=120`,
    "Supported: path,gruu,outbound", ...(auth ? [`Authorization: ${auth}`] : []), "Content-Length: 0", "", ""].join("\r\n");
}
const sdp = "v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=route-test\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\nm=audio 40000 RTP/AVP 0 101\r\na=rtpmap:0 PCMU/8000\r\na=rtpmap:101 telephone-event/8000\r\na=fmtp:101 0-16\r\n";
function invite(auth = "") {
  const uri = `sip:${number}@${host}`;
  return [`INVITE ${uri} SIP/2.0`, `Via: SIP/2.0/WS client.invalid;branch=${branch()};rport`, "Max-Forwards: 70",
    `To: <${uri}>`, `From: <sip:${user}@${host}>;tag=${tag}`, `Call-ID: ${callId}`,
    `CSeq: ${sequence++} INVITE`, `Contact: <sip:${user}@client.invalid;transport=ws>`, "Content-Type: application/sdp",
    ...(auth ? [`Authorization: ${auth}`] : []), `Content-Length: ${Buffer.byteLength(sdp)}`, "", sdp].join("\r\n");
}
const timeout = setTimeout(() => { console.error("TIMEOUT"); process.exit(2); }, 15000);
ws.onopen = () => ws.send(register());
ws.onmessage = event => {
  const message = String(event.data), first = message.split(/\r?\n/, 1)[0];
  console.log(first);
  if (first.includes("401")) {
    const challenge = message.match(/^WWW-Authenticate:\s*(.*)$/mi)?.[1];
    if (++attempt === 1) ws.send(register(digest(challenge, "REGISTER", `sip:${host}`)));
    else if (attempt === 2) ws.send(invite(digest(challenge, "INVITE", `sip:${number}@${host}`)));
    else { clearTimeout(timeout); console.error("AUTH_FAILED"); process.exit(1); }
  } else if (first.includes("200") && message.includes("CSeq:") && message.includes("REGISTER")) {
    ws.send(invite());
  } else if (/^SIP\/2.0\s+(100|180|183|480|481|484|486|488|503|603)/.test(first)) {
    if (/\s(480|481|484|486|488|503|603)\s/.test(first)) { clearTimeout(timeout); ws.close(); console.log("SIP_OUTBOUND_ROUTE_REACHED"); process.exit(0); }
  }
};
ws.onerror = () => { clearTimeout(timeout); console.error("WS_ERROR"); process.exit(1); };
