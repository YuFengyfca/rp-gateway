import crypto from "node:crypto";

const [user, password] = process.argv.slice(2);
if (!user || !password) throw new Error("usage: node test_sip_ws.mjs USER PASSWORD");
const host = "works.caufo.me";
const ws = new WebSocket(`wss://${host}/call/ws`, "sip");
let sequence = 1;
let attempts = 0;
const callId = `test-${Date.now()}@client`;
const tag = `t${Date.now()}`;
const branch = () => `z9hG4bK${crypto.randomBytes(8).toString("hex")}`;

function authorization(challenge) {
  const realm = challenge.match(/realm="([^"]+)/)?.[1];
  const nonce = challenge.match(/nonce="([^"]+)/)?.[1];
  if (!realm || !nonce) throw new Error("missing digest challenge");
  const uri = `sip:${host}`;
  const md5 = value => crypto.createHash("md5").update(value).digest("hex");
  const qop = challenge.match(/qop="?([^", ]+)/)?.[1];
  const nc = "00000001", cnonce = "c0ffee";
  const response = qop
    ? md5(`${md5(`${user}:${realm}:${password}`)}:${nonce}:${nc}:${cnonce}:${qop}:${md5(`REGISTER:${uri}`)}`)
    : md5(`${md5(`${user}:${realm}:${password}`)}:${nonce}:${md5(`REGISTER:${uri}`)}`);
  return `Digest username="${user}", realm="${realm}", nonce="${nonce}", uri="${uri}", response="${response}"${qop ? `, qop=${qop}, nc=${nc}, cnonce="${cnonce}"` : ""}`;
}

function register(auth = "") {
  return [
    `REGISTER sip:${host} SIP/2.0`,
    `Via: SIP/2.0/WS client.invalid;branch=${branch()};rport`,
    "Max-Forwards: 70",
    `To: <sip:${user}@${host}>`,
    `From: <sip:${user}@${host}>;tag=${tag}`,
    `Call-ID: ${callId}`,
    `CSeq: ${sequence++} REGISTER`,
    `Contact: <sip:${user}@client.invalid;transport=ws>;expires=120`,
    "Supported: path,gruu,outbound",
    ...(auth ? [`Authorization: ${auth}`] : []),
    "Content-Length: 0", "", ""
  ].join("\r\n");
}

const timeout = setTimeout(() => { console.error("TIMEOUT"); process.exit(2); }, 12000);
ws.onopen = () => ws.send(register());
ws.onmessage = event => {
  const message = String(event.data);
  const first = message.split(/\r?\n/, 1)[0];
  console.log(first);
  if (first.includes("401")) {
    if (++attempts > 2) { console.error(message.slice(0, 1000)); process.exit(1); }
    const challenge = message.match(/^WWW-Authenticate:\s*(.*)$/mi)?.[1];
    console.error(`CHALLENGE ${challenge}`);
    ws.send(register(authorization(challenge)));
  } else if (first.includes("200")) {
    clearTimeout(timeout); ws.close(); console.log("SIP_WS_REGISTER_OK"); process.exit(0);
  } else if (/^SIP\/2.0\s+/.test(first)) {
    clearTimeout(timeout); console.error("UNEXPECTED_RESPONSE"); process.exit(1);
  }
};
ws.onerror = () => { clearTimeout(timeout); console.error("WS_ERROR"); process.exit(1); };
