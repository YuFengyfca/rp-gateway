// Native macOS WKWebView media check. Synthetic440Hz only; no device microphone.
// The controller originates an isolated PBX Echo after the ready JSON record.
import AppKit
import Foundation
import CryptoKit
import WebKit
import Network

final class MediaNavigation: NSObject, WKNavigationDelegate {
    var loaded = false
    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) { loaded = true }
}

@main struct SystemWebKitMedia {
    static func spin(_ seconds: Double) { RunLoop.main.run(until: Date().addingTimeInterval(seconds)) }
    static func json(_ value: Any) throws -> String {
        String(data: try JSONSerialization.data(withJSONObject: value, options: [.fragmentsAllowed]), encoding: .utf8)!
    }
    static func js(_ web: WKWebView, _ source: String) throws -> Any {
        var done = false, value: Any?, failure: Error?
        web.evaluateJavaScript(source) { result, error in value = result; failure = error; done = true }
        let until = Date().addingTimeInterval(5)
        while !done && Date() < until { spin(0.01) }
        guard done, failure == nil else { throw NSError(domain: "JavaScriptEvaluation", code: 1) }
        return value ?? NSNull()
    }
    static func main() throws {
        NSApplication.shared.setActivationPolicy(.prohibited)
        guard CommandLine.arguments.count == 4 || CommandLine.arguments.count == 5 else { return }
        let attempt = CommandLine.arguments[1], accessPath = CommandLine.arguments[2], resultPath = CommandLine.arguments[3]
        guard UUID(uuidString: attempt) != nil else { return }
        let caller = "check-" + attempt.prefix(8)
        let access = try String(contentsOfFile: accessPath, encoding: .utf8)
        let fields = Dictionary(uniqueKeysWithValues: access.split(separator: "\n").compactMap { line -> (String,String)? in
            guard let separator = line.range(of: ": ") else { return nil }
            return (String(line[..<separator.lowerBound]), String(line[separator.upperBound...]))
        })
        guard let username = fields["Username"], let password = fields["Password"] else { return }
        let supplied = ProcessInfo.processInfo.environment["ORIGINAL_SIM_TURN_ICE"]
        let publicCredentials = ProcessInfo.processInfo.environment["ORIGINAL_SIM_FORCE_RELAY"] == "1"
        let registrationOnly = ProcessInfo.processInfo.environment["ORIGINAL_SIM_REGISTER_ONLY"] == "1"
        let receiverCompatibility = ProcessInfo.processInfo.environment["ORIGINAL_SIM_RECEIVER_COMPATIBILITY"] == "1"
        let ice = try supplied.map { try JSONSerialization.jsonObject(with: Data($0.utf8)) as! [[String: Any]] } ?? []
        guard publicCredentials || (ice.count == 1 && ice[0]["urls"] as? String == "turn:8.138.218.226:19998?transport=tcp") else { return }
        var record: [String: Any] = ["attempt": attempt, "caller": caller, "browserEngine": "System macOS WKWebView",
            "cellularCallsPlaced": 0, "physicalMicrophones": 0, "audioSaved": false, "success": false,
            "iceCredentialSource": supplied == nil ? "authenticated public session" : "isolated stage override"]
        let config = WKWebViewConfiguration()
        config.websiteDataStore = .nonPersistent()
        if let rawPort = ProcessInfo.processInfo.environment["ORIGINAL_SIM_BROWSER_SOCKS_PORT"] {
            guard let port = UInt16(rawPort), port > 1024 else { return }
            var proxy = ProxyConfiguration(socksv5Proxy: .hostPort(host: "127.0.0.1", port: NWEndpoint.Port(rawValue: port)!))
            proxy.allowFailover = false
            config.websiteDataStore.proxyConfigurations = [proxy]
            record["httpsTransport"] = "Owned loopback SSH SOCKS; real hostname and certificate validation"
        }
        record["receiverCompatibilityMode"] = receiverCompatibility
        record["physicalIPhoneOutputVerified"] = false
        config.mediaTypesRequiringUserActionForPlayback = []
        let bootstrap = """
        (()=>{
          const ice=\(try json(ice));window.systemMedia={peers:[],contexts:[],signaling:[],contact:null,latest:null,errors:[]};
          const state=window.systemMedia,PC=RTCPeerConnection;
          state.sources=[];state.destinations=[];state.edges=[];state.sinkSelections=[];
          const source=AudioContext.prototype.createMediaStreamSource,destination=AudioContext.prototype.createMediaStreamDestination;
          AudioContext.prototype.createMediaStreamSource=function(stream){const node=source.call(this,stream);state.sources.push({node,stream});return node;};
          AudioContext.prototype.createMediaStreamDestination=function(){const node=destination.call(this);state.destinations.push(node);return node;};
          if(\(receiverCompatibility ? "true" : "false")){
            Object.defineProperty(navigator,'userAgent',{configurable:true,value:'Mozilla/5.0 (iPhone) AppleWebKit/605.1.15'});
            const devices=navigator.mediaDevices;
            Object.defineProperty(Object.getPrototypeOf(devices),'enumerateDevices',{configurable:true,value:async()=>[{kind:'audiooutput',deviceId:'fixture-receiver',label:'接收器'},{kind:'audiooutput',deviceId:'fixture-speaker',label:'扬声器'}]});
            Object.defineProperty(HTMLMediaElement.prototype,'setSinkId',{configurable:true,value:async function(id){this.fixtureSink=id;state.sinkSelections.push(id);}});
            Object.defineProperty(HTMLMediaElement.prototype,'sinkId',{configurable:true,get(){return this.fixtureSink||'';}});
          }
          addEventListener('error',e=>{if(state.errors.length<8)state.errors.push(String(e.message||'script error').replace(/[A-Za-z0-9+/_-]{32,}={0,2}/g,'[withheld]').slice(0,180));});
          if(ice.length){const fetchActual=window.fetch;window.fetch=async function(input,options){const response=await fetchActual.call(this,input,options);if(String(input)==='/sms/api/calls/session'&&response.ok){const body=await response.json();return new Response(JSON.stringify({...body,iceServers:[{urls:'stun:8.138.218.226:19999'},...ice],iceExpiresAtMs:Number(ice[0].username.split(':')[0])*1000}),{status:response.status,headers:response.headers});}return response;};}
          window.RTCPeerConnection=new Proxy(PC,{construct(target,args,newTarget){const c={...(args[0]||{}),iceTransportPolicy:'relay'};if(ice.length)c.iceServers=ice;const p=Reflect.construct(target,[c],newTarget);state.peers.push(p);return p;}});
          const play=HTMLMediaElement.prototype.play;HTMLMediaElement.prototype.play=function(){this.volume=0;return play.call(this);};
          const connect=AudioNode.prototype.connect;AudioNode.prototype.connect=function(target,...rest){state.edges.push([this,target]);if(target instanceof AudioDestinationNode)return target;return connect.call(this,target,...rest);};
          const synthetic=async()=>{const c=new AudioContext(),o=c.createOscillator(),g=c.createGain(),d=c.createMediaStreamDestination();state.contexts.push(c);o.frequency.value=440;g.gain.value=.12;o.connect(g);g.connect(d);o.start();await c.resume();return d.stream;};
          const devices=navigator.mediaDevices;Object.defineProperty(Object.getPrototypeOf(devices),'getUserMedia',{value:synthetic,configurable:true,writable:true});Object.defineProperty(navigator,'mediaDevices',{value:devices,configurable:true});state.synthetic=synthetic;
          const send=WebSocket.prototype.send;
          function inspect(direction,text){if(typeof text!=='string')return;
            if(direction==='sent'&&text.startsWith('REGISTER '))state.contact=text.match(/^Contact:\\s*<sip:([a-z0-9]{1,32})@/im)?.[1];
            if(direction==='received'&&text.startsWith('INVITE '))state.latest={from:text.match(/^From:\\s*[^\\r\\n]*?<sip:([^@;>]+)@/im)?.[1],id:text.match(/^Call-ID:\\s*([^\\r\\n]+)/im)?.[1]};
            const seq=text.match(/^CSeq:\\s*(\\d+)\\s+(INVITE|ACK|BYE|CANCEL)\\s*$/im);
            if(seq&&state.signaling.length<80)state.signaling.push({direction,start:text.split('\\r\\n',1)[0].replace(/sip:[^ @]+@/g,'sip:callee@'),method:seq[2],sequence:Number(seq[1]),callId:text.match(/^Call-ID:\\s*([^\\r\\n]+)/im)?.[1]});
          }
          const Socket=WebSocket;window.WebSocket=new Proxy(Socket,{construct(target,args,newTarget){const socket=Reflect.construct(target,args,newTarget);socket.addEventListener('message',e=>inspect('received',e.data));return socket;}});
          Socket.prototype.send=function(text){inspect('sent',text);return send.call(this,text);};
          addEventListener('DOMContentLoaded',()=>{document.querySelector('#remoteAudio').volume=0;});
        })();
        """
        config.userContentController.addUserScript(WKUserScript(source: bootstrap, injectionTime: .atDocumentStart, forMainFrameOnly: true))
        let web = WKWebView(frame: NSRect(x: 0, y: 0, width: 390, height: 844), configuration: config)
        let window = NSWindow(contentRect: web.frame, styleMask: .borderless, backing: .buffered, defer: false)
        window.contentView = web
        let navigation = MediaNavigation(); web.navigationDelegate = navigation
        var answered = false
        do {
            let pageURL = CommandLine.arguments.count == 5 ? CommandLine.arguments[4] : "https://works.caufo.me/call/"
            guard pageURL == "https://works.caufo.me/call/" || pageURL.range(of: "^https://works\\.caufo\\.me/call/verify-[0-9a-f-]{36}/index\\.html$", options: .regularExpression) != nil else { throw NSError(domain: "PageAllowlist", code: 1) }
            web.load(URLRequest(url: URL(string: pageURL)!, cachePolicy: .reloadIgnoringLocalCacheData))
            var deadline = Date().addingTimeInterval(18)
            while !navigation.loaded && Date() < deadline { spin(0.02) }
            guard navigation.loaded else { throw NSError(domain: "PageLoad", code: 1) }
            guard try js(web, "navigator.mediaDevices.getUserMedia===window.systemMedia.synthetic") as? Bool == true else { throw NSError(domain: "SyntheticMediaBinding", code: 1) }
            // didFinish confirms navigation, not that this page's module
            // graph has installed its connection handler. Observe the actual
            // handler before driving the UI; this view is not a standalone PWA.
            deadline = Date().addingTimeInterval(12)
            var handlersReady = false
            while Date() < deadline {
                handlersReady = try js(web, "typeof document.querySelector('#connect').onclick==='function'&&typeof window.originalCardConnect==='function'") as? Bool == true
                if handlersReady { break }; spin(0.04)
            }
            guard handlersReady else { throw NSError(domain: "PageHandlers", code: 1) }
            record["pageHandlersVerified"] = true
            let login = ["username": username, "password": password]
            _ = try js(web, """
            window.systemMedia.login='pending';(async()=>{try{const r=await fetch('/sms/api/calls/login',{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json','X-Phone-Gateway':'1'},body:JSON.stringify(\(try json(login)))});window.systemMedia.login=r.status;if(r.ok)document.querySelector('#connect').click();}catch(_){window.systemMedia.login='failed';}})();true
            """)
            deadline = Date().addingTimeInterval(16)
            var contact: String?
            while Date() < deadline {
                let status = try js(web, "({connected:document.querySelector('#connectionStatus').textContent==='已连接',contact:systemMedia.contact,login:systemMedia.login})") as? [String: Any] ?? [:]
                if status["connected"] as? Bool == true { contact = status["contact"] as? String; break }
                spin(0.05)
            }
            guard let contact, contact.range(of: "^[a-z0-9]{1,32}$", options: .regularExpression) != nil else { throw NSError(domain: "Registration", code: 1) }
            print(try json(["phase": "incoming-media-ready", "attempt": attempt, "contactUser": contact, "caller": caller])); fflush(stdout)
            record["contactUser"] = contact
            if registrationOnly {
                record["success"] = true
                record["registrationOnly"] = true
            } else {
            deadline = Date().addingTimeInterval(35)
            var dialog: String?
            while Date() < deadline {
                let latest = try js(web, "systemMedia.latest||{}") as? [String: Any] ?? [:]
                if latest["from"] as? String == caller, try js(web, "!document.querySelector('#incoming').hidden") as? Bool == true {
                    dialog = latest["id"] as? String; break
                }
                spin(0.1)
            }
            guard let dialog else { throw NSError(domain: "MatchingOffer", code: 1) }
            record["dialog"] = dialog
            _ = try js(web, "document.querySelector('#answer').click();true"); answered = true
            deadline = Date().addingTimeInterval(13)
            var active = false
            while Date() < deadline {
                active = try js(web, "document.querySelector('#callStatus').textContent==='通话中'&&document.querySelector('#remoteAudio').srcObject?.getAudioTracks().some(t=>t.readyState==='live')") as? Bool == true
                if active { break }; spin(0.05)
            }
            guard active else { throw NSError(domain: "MediaAnswer", code: 1) }
            _ = try js(web, """
            systemMedia.analysis=null;(async()=>{try{const output=document.querySelector('#remoteAudio'),playbackStart=output.currentTime,c=new AudioContext(),source=c.createMediaStreamSource(output.srcObject),a=c.createAnalyser();systemMedia.contexts.push(c);a.fftSize=8192;source.connect(a);await c.resume();const begin=performance.now(),values=[];
            while(performance.now()-begin<7000){const data=new Float32Array(a.fftSize),spectrum=new Float32Array(a.frequencyBinCount);a.getFloatTimeDomainData(data);a.getFloatFrequencyData(spectrum);let peak=1;for(let i=2;i<spectrum.length;i++)if(spectrum[i]>spectrum[peak])peak=i;let packets=0;for(const peer of systemMedia.peers)for(const t of (await peer.getStats()).values())if(t.type==='inbound-rtp'&&t.kind==='audio')packets+=t.packetsReceived||0;values.push({ms:performance.now()-begin,playbackTime:output.currentTime,packets,rms:Math.sqrt(data.reduce((s,x)=>s+x*x,0)/data.length),peakHz:peak*c.sampleRate/a.fftSize});await new Promise(r=>setTimeout(r,100));}
            const freshKnown=values.filter((v,i)=>i>0&&v.packets>values[i-1].packets&&v.playbackTime>values[i-1].playbackTime&&v.rms>.01&&Math.abs(v.peakHz-440)<15);
            const knownSpanMs=freshKnown.length>1?freshKnown.at(-1).ms-freshKnown[0].ms:0,knownPacketProgress=freshKnown.length>1?freshKnown.at(-1).packets-freshKnown[0].packets:0,maxKnownGapMs=Math.max(0,...freshKnown.slice(1).map((v,i)=>v.ms-freshKnown[i].ms));
            const outputTracks=document.querySelector('#remoteAudio').srcObject.getAudioTracks(),receiveTracks=systemMedia.peers.flatMap(p=>p.getReceivers().map(r=>r.track)),sendTracks=systemMedia.peers.flatMap(p=>p.getSenders().map(s=>s.track));
            const directRemoteTrackAssociation=outputTracks.length>0&&outputTracks.every(t=>receiveTracks.includes(t)&&!sendTracks.includes(t));
            const localDestination=systemMedia.destinations.find(node=>node.stream===document.querySelector('#remoteAudio').srcObject);
            const incomingSource=systemMedia.sources.find(item=>item.stream.getAudioTracks().length>0&&item.stream.getAudioTracks().every(t=>receiveTracks.includes(t)&&!sendTracks.includes(t))&&systemMedia.edges.some(edge=>edge[0]===item.node&&edge[1]===localDestination));
            const localBridgeAssociation=!!localDestination&&!!incomingSource&&outputTracks.length===1;
            const remoteTrackAssociation=\(receiverCompatibility ? "localBridgeAssociation" : "directRemoteTrackAssociation");
            const configurations=systemMedia.peers.map(p=>({policy:p.getConfiguration().iceTransportPolicy,urls:p.getConfiguration().iceServers.flatMap(v=>v.urls)})),pairs=[];let receivedPackets=0;for(const p of systemMedia.peers){const stats=await p.getStats();for(const t of stats.values()){if(t.type==='inbound-rtp')receivedPackets+=t.packetsReceived||0;if(t.type!=='transport'||!t.selectedCandidatePairId)continue;const pair=stats.get(t.selectedCandidatePairId),local=pair&&stats.get(pair.localCandidateId);if(local)pairs.push({state:pair.state,localType:local.candidateType,relayProtocol:local.relayProtocol||null,port:local.port||null,url:local.url||null,bytesReceived:pair.bytesReceived,bytesSent:pair.bytesSent});}}
            systemMedia.analysis={elapsedMs:performance.now()-begin,samples:values.length,sampleProgress:values,freshKnownSamples:freshKnown.length,knownSpanMs,knownPacketProgress,maxKnownGapMs,knownToneFrames:values.filter(v=>v.rms>.01&&Math.abs(v.peakHz-440)<15).length,peakRms:Math.max(...values.map(v=>v.rms)),remoteTrackAssociation,directRemoteTrackAssociation,localBridgeAssociation,outputSink:output.sinkId||'',playbackStartedAt:playbackStart,playbackEndedAt:output.currentTime,playbackAdvancing:!output.paused&&output.readyState>=2&&output.currentTime>playbackStart,receivedPackets,configurations,pairs};source.disconnect();await c.close();}catch(_){systemMedia.analysis={error:'MediaAnalysis'};}})();true
            """)
            deadline = Date().addingTimeInterval(13)
            var analysis: [String: Any]?
            while Date() < deadline {
                analysis = try js(web, "systemMedia.analysis") as? [String: Any]
                if analysis != nil { break }; spin(0.1)
            }
            guard let analysis else { throw NSError(domain: "MediaAnalysisTimeout", code: 1) }
            record["media"] = analysis
            let configurations = analysis["configurations"] as? [[String: Any]] ?? []
            // A hidden WKWebView may throttle 100 ms timers. Require observed
            // tone across real elapsed time plus fresh RTP and playback, not
            // an arbitrary count of polling callbacks. Keep the observations.
            guard (analysis["freshKnownSamples"] as? Int ?? 0) >= 3,
                  (analysis["knownSpanMs"] as? Double ?? 0) >= 5000,
                  (analysis["maxKnownGapMs"] as? Double ?? .infinity) <= 1250,
                  (analysis["knownPacketProgress"] as? Int ?? 0) > 200
                  else { throw NSError(domain: "KnownSignalProgress", code: 1) }
            guard analysis["remoteTrackAssociation"] as? Bool == true,
                  analysis["playbackAdvancing"] as? Bool == true
                  else { throw NSError(domain: "PlaybackPath", code: 1) }
            guard !configurations.isEmpty,
                  configurations.allSatisfy({ item in
                      let urls = item["urls"] as? [String] ?? []
                      return item["policy"] as? String == "relay" && urls.contains("turn:8.138.218.226:19998?transport=tcp") &&
                          urls.allSatisfy({ ["stun:8.138.218.226:19999", "turn:8.138.218.226:19998?transport=tcp"].contains($0) })
                  }) else { throw NSError(domain: "RelayConfiguration", code: 1) }
            if receiverCompatibility && analysis["outputSink"] as? String != "fixture-receiver" {
                throw NSError(domain: "ReceiverSelection", code: 1)
            }
            record["success"] = true
            }
        } catch {
            record["failure"] = (error as NSError).domain
            record["diagnostic"] = try? js(web, "({login:systemMedia.login??null,connection:document.querySelector('#connectionStatus')?.textContent,loginStatus:document.querySelector('#loginStatus')?.textContent,connectDisabled:document.querySelector('#connect')?.disabled,handlerType:typeof document.querySelector('#connect').onclick,bootstrapType:typeof window.originalCardConnect,errors:systemMedia.errors})")
        }
        if answered { _ = try? js(web, "if(!document.querySelector('#hangup').disabled)document.querySelector('#hangup').click();true"); spin(0.6) }
        record["signaling"] = (try? js(web, "systemMedia.signaling")) as? [[String: Any]] ?? []
        _ = try? js(web, "document.querySelector('#disconnect').click();true")
        spin(0.7)
        // Identify only this ephemeral test login. Never prune other sessions
        // by creation time or assume a fired fetch completed before teardown.
        var cookiesRead = false
        web.configuration.websiteDataStore.httpCookieStore.getAllCookies { cookies in
            if let cookie = cookies.first(where: { $0.name == "__Host-original-card" && $0.domain.trimmingCharacters(in: CharacterSet(charactersIn: ".")) == "works.caufo.me" }),
               cookie.value.range(of: "^[0-9a-f]{64}$", options: .regularExpression) != nil {
                record["ownedSessionHash"] = SHA256.hash(data: Data(cookie.value.utf8)).map { String(format: "%02x", $0) }.joined()
            }
            cookiesRead = true
        }
        let cookieDeadline = Date().addingTimeInterval(3)
        while !cookiesRead && Date() < cookieDeadline { spin(0.02) }
        _ = try? js(web, "systemMedia.logoutStatus=null;fetch('/sms/api/calls/logout',{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json','X-Phone-Gateway':'1'},body:'{}'}).then(r=>systemMedia.logoutStatus=r.status).catch(()=>systemMedia.logoutStatus=-1);true")
        let logoutDeadline = Date().addingTimeInterval(5)
        var logoutStatus: Int?
        while Date() < logoutDeadline {
            logoutStatus = (try? js(web, "systemMedia.logoutStatus")) as? Int
            if logoutStatus != nil { break }; spin(0.03)
        }
        record["logoutStatus"] = logoutStatus ?? -2
        if logoutStatus != 200 { record["success"] = false; record["failure"] = "LogoutUnconfirmed" }
        _ = try? js(web, "for(const p of systemMedia.peers)p.close();for(const c of systemMedia.contexts)c.close().catch(()=>{});true")
        web.stopLoading(); web.loadHTMLString("", baseURL: nil)
        record["finishedAt"] = ISO8601DateFormatter().string(from: Date())
        let data = try JSONSerialization.data(withJSONObject: record, options: [.prettyPrinted, .sortedKeys])
        try data.write(to: URL(fileURLWithPath: resultPath), options: .atomic)
        print(String(data: try JSONSerialization.data(withJSONObject: record), encoding: .utf8)!); fflush(stdout)
        if record["success"] as? Bool != true { exit(1) }
    }
}
