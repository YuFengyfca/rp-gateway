// Bounded transport/lifecycle checks, using a fake native handler. No network.
import vm from 'node:vm';
import fs from 'node:fs';
import assert from 'node:assert/strict';
import {randomUUID} from 'node:crypto';
const source = fs.readFileSync(new URL('../native-websocket.js', import.meta.url), 'utf8');
function fixture(origin = 'https://works.caufo.me', pathname = '/call/') {
  const posts = [];
  class CloseEvent extends Event { constructor(type, options) { super(type); Object.assign(this, options); } }
  const sandbox = {location: {origin, pathname}, EventTarget, Event, MessageEvent, CloseEvent,
    DOMException, TextEncoder, crypto: {randomUUID}, window: {webkit: {messageHandlers: {
      originalCardSocket: {postMessage: value => posts.push(value)}
    }}}};
  vm.runInNewContext(source, sandbox);
  return {window: sandbox.window, posts};
}
const endpoint = 'wss://works.caufo.me/call/ws';
const {window, posts} = fixture();
const Socket = window.WebSocket;
for (const [url, protocol] of [[endpoint + '?x=1', 'sip'], ['wss://elsewhere/call/ws', 'sip'],
                             [endpoint, ['sip', 'other']], [endpoint, 'other']]) {
  assert.throws(() => new Socket(url, protocol), {name: 'SecurityError'});
}
assert.equal(posts.length, 0);
console.log('PASS endpoint/protocol allowlist');
const socket = new Socket(endpoint, 'sip');
const id = posts[0].id;
assert.throws(() => new Socket(endpoint, 'sip'), {name: 'InvalidStateError'});
assert.throws(() => socket.send('fixture'), {name: 'InvalidStateError'});
window.__originalCardSocketEvent({id: randomUUID(), type: 'open'});
assert.equal(socket.readyState, 0);
window.__originalCardSocketEvent({id, type: 'open'});
assert.equal(socket.readyState, 1); assert.equal(socket.protocol, 'sip');
console.log('PASS single connection and stale callback rejection');
let received, closed = 0;
socket.addEventListener('message', event => { received = event.data; });
socket.onclose = () => closed++;
socket.send('你好'); assert.equal(socket.bufferedAmount, 6);
window.__originalCardSocketEvent({id, type: 'sent', bytes: 6});
assert.equal(socket.bufferedAmount, 0);
window.__originalCardSocketEvent({id, type: 'message', text: 'fixture'});
assert.equal(received, 'fixture');
console.log('PASS text delivery and UTF-8 buffer accounting');
socket.send('x'.repeat(65536)); socket.send('x');
assert.equal(socket.readyState, 2); assert.equal(posts.at(-1).action, 'close');
const postsBeforeClose = posts.length;
socket.send('ignored'); socket.close(); assert.equal(posts.length, postsBeforeClose);
window.__originalCardSocketEvent({id, type: 'close', code: 1006, clean: false});
assert.equal(socket.readyState, 3); assert.equal(socket.bufferedAmount, 0); assert.equal(closed, 1);
window.__originalCardSocketEvent({id, type: 'message', text: 'stale'});
assert.equal(received, 'fixture');
const next = new Socket(endpoint, 'sip'); assert.equal(next.readyState, 0);
console.log('PASS bounded queue, close, and fresh connection');
assert.equal(fixture('https://elsewhere').window.WebSocket, undefined);
assert.equal(fixture('https://8.138.218.226').window.WebSocket, undefined);
assert.equal(fixture('https://works.caufo.me.evil.example').window.WebSocket, undefined);
assert.equal(fixture('https://works.caufo.me', '/sms/').window.WebSocket, undefined);
assert.equal(window.__originalCardVoice.sipDomain, 'works.caufo.me');
console.log('PASS bridge restricted to original-card page');
