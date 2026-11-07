// SIP.js transport for the project's fixed native TLS route. Media continues
// to use WebKit WebRTC; this bridge carries bounded SIP text only.
(() => {
  'use strict';
  if (location.origin !== 'https://works.caufo.me' || !location.pathname.startsWith('/call/')) return;
  const endpoint = 'wss://works.caufo.me/call/ws';
  const sockets = new Map();
  const limit = 65536;
  const bytes = value => new TextEncoder().encode(value).length;
  const post = value => window.webkit.messageHandlers.originalCardSocket.postMessage(value);
  class CardSocket extends EventTarget {
    static CONNECTING = 0; static OPEN = 1; static CLOSING = 2; static CLOSED = 3;
    #id = crypto.randomUUID(); #state = 0; #buffer = 0; #protocol = '';
    constructor(url, protocols) {
      super();
      const list = typeof protocols === 'string' ? [protocols] : protocols;
      if (String(url) !== endpoint || !Array.isArray(list) || list.length !== 1 || list[0] !== 'sip') {
        throw new DOMException('Unsupported endpoint or protocol', 'SecurityError');
      }
      if (sockets.size) throw new DOMException('Connection already exists', 'InvalidStateError');
      this.binaryType = 'arraybuffer';
      sockets.set(this.#id, this);
      post({action: 'open', id: this.#id, url: endpoint, protocol: 'sip'});
    }
    get url() { return endpoint; }
    get readyState() { return this.#state; }
    get bufferedAmount() { return this.#buffer; }
    get protocol() { return this.#protocol; }
    get extensions() { return ''; }
    send(data) {
      if (this.#state === 0) throw new DOMException('Connecting', 'InvalidStateError');
      if (this.#state !== 1) return;
      if (typeof data !== 'string') throw new TypeError('SIP text required');
      const size = bytes(data);
      if (size > limit || this.#buffer + size > limit) { this.close(); return; }
      this.#buffer += size;
      post({action: 'send', id: this.#id, text: data});
    }
    close(code = 1000, reason = '') {
      if (code !== 1000 || bytes(String(reason)) > 123) throw new DOMException('Invalid close', 'InvalidAccessError');
      if (this.#state >= 2) return;
      this.#state = 2;
      post({action: 'close', id: this.#id});
    }
    _event(value) {
      if (value.type === 'sent') { this.#buffer = Math.max(0, this.#buffer - value.bytes); return; }
      let event;
      if (value.type === 'open') {
        if (this.#state !== 0) return;
        this.#state = 1; this.#protocol = 'sip'; event = new Event('open');
      } else if (value.type === 'message') {
        if (this.#state !== 1) return;
        event = new MessageEvent('message', {data: value.text});
      } else if (value.type === 'close') {
        this.#state = 3; this.#buffer = 0; sockets.delete(this.#id);
        event = new CloseEvent('close', {code: value.code, wasClean: value.clean, reason: ''});
      } else if (value.type === 'error') { event = new Event('error'); }
      if (event) { this.dispatchEvent(event); this['on' + event.type]?.call(this, event); }
    }
  }
  Object.defineProperty(window, '__originalCardSocketEvent', {
    value: value => sockets.get(value.id)?._event(value), writable: false, configurable: false
  });
  Object.defineProperty(window, '__originalCardVoice', {
    value: Object.freeze({sipDomain: 'works.caufo.me'}), writable: false, configurable: false
  });
  window.WebSocket = CardSocket;
})();
