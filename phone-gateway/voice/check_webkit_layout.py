#!/usr/bin/env python3
"""Offline Mac WebKit layout checks of the exact phone page.

No credentials, external requests, SIP registration, calls or physical media.
Synthetic SMS only. This is Mac WebKit evidence, not an iPhone runtime test.
"""
from pathlib import Path
import hashlib
import json
import re
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent
SWIFT = r'''
import AppKit
import Foundation
import WebKit
final class Navigation: NSObject, WKNavigationDelegate {
    var done = false
    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) { done = true }
}
@main struct Check {
    static func spin(_ seconds: Double) { RunLoop.main.run(until: Date().addingTimeInterval(seconds)) }
    static func js(_ web: WKWebView, _ source: String) throws -> Any {
        var done = false; var result: Any?; var failure: Error?
        web.evaluateJavaScript(source) { value, error in result = value; failure = error; done = true }
        let deadline = Date().addingTimeInterval(8)
        while !done && Date() < deadline { spin(0.01) }
        if let failure { throw failure }
        precondition(done, "WebKit evaluation timeout")
        return result ?? NSNull()
    }
    static func main() throws {
        NSApplication.shared.setActivationPolicy(.prohibited)
        let web = WKWebView(frame: NSRect(x: 0, y: 0, width: 390, height: 844))
        let window = NSWindow(contentRect: web.frame, styleMask: .borderless, backing: .buffered, defer: false)
        window.contentView = web
        let navigation = Navigation(); web.navigationDelegate = navigation
        web.loadHTMLString(try String(contentsOfFile: CommandLine.arguments[1], encoding: .utf8), baseURL: URL(fileURLWithPath: CommandLine.arguments[1]).deletingLastPathComponent())
        let deadline = Date().addingTimeInterval(15)
        while !navigation.done && Date() < deadline { spin(0.02) }
        precondition(navigation.done,"WebKit initial load timeout loading=\(web.isLoading) URL=\(String(describing:web.url))")
        spin(0.4)
        _ = try js(web, "document.getElementById('login').hidden=true;document.getElementById('dial').hidden=false;true")
        var states = 0
        for mode in ["idle", "keypad", "incoming"] {
            let setup = """
              document.body.dataset.panel='phone'; document.body.classList.remove('conversation-open');
              for(const id of ['phonePanel','dial'])document.getElementById(id).hidden=false;
              document.getElementById('smsPanel').hidden=true;
              if(\(mode != "idle"))document.body.dataset.callView='\(mode == "incoming" ? "ringing" : "active")';else delete document.body.dataset.callView;
              document.getElementById('incoming').hidden=\(mode != "incoming");
              document.getElementById('idleKeypad').hidden=\(mode != "idle");
              document.getElementById('callControls').hidden=\(mode != "keypad");
              document.getElementById('keypad').hidden=\(mode != "keypad");
              document.getElementById('callDuration').hidden=\(mode != "keypad");
              document.getElementById('call').hidden=\(mode != "idle");
              document.getElementById('deleteDigit').hidden=\(mode != "idle");
              document.getElementById('hangup').hidden=\(mode != "keypad"); true;
              """
            _ = try js(web, setup)
            for (width,height) in [(390,844),(375,667),(320,568),(390,600),(844,390),(568,320)] {
                window.setContentSize(NSSize(width:width,height:height)); web.setFrameSize(NSSize(width:width,height:height))
                _ = try js(web, "fitPhoneViewport();true"); spin(0.4);_ = try js(web, "fitPhoneViewport();true")
                let result = try js(web, #"""
                  (()=>{const visible=e=>e.getClientRects().length&&getComputedStyle(e).visibility!=='hidden';
                    const rect=e=>{const r=e.getBoundingClientRect();return {id:e.id||e.dataset.dial||e.dataset.tone,x:r.x,y:r.y,w:r.width,h:r.height,right:r.right,bottom:r.bottom,circle:e.matches('[data-dial],[data-tone]')};};
                    return {width:innerWidth,height:innerHeight,debug:{visibility:document.visibilityState,key:document.getElementById('dial').style.getPropertyValue('--dial-key'),main:document.querySelector('main').clientHeight,dial:document.getElementById('dial').clientHeight,viewport:visualViewport.height},scroll:document.scrollingElement.scrollHeight,tab:(document.querySelector('.bottom-tabs').getBoundingClientRect().height?document.querySelector('.bottom-tabs').getBoundingClientRect().top:innerHeight),
                    boxes:[...document.querySelectorAll('#pageTitle,[data-call-device],[data-call-sim],#number,#call,#hangup,#answer,#decline,#mute,#speaker,#keypadToggle,#deleteDigit,[data-dial],[data-tone]')].filter(visible).map(rect)};})()
                  """#) as! [String:Any]
                let h = result["height"] as! Double, w = result["width"] as! Double, tab = result["tab"] as! Double
                precondition((result["scroll"] as! Double) <= h+1, "WebKit root scroll: \(mode) \(width)x\(height)")
                for box in result["boxes"] as! [[String:Any]] {
                    let bw = box["w"] as! Double, bh = box["h"] as! Double
                    precondition((box["x"] as! Double)>=(-1) && (box["y"] as! Double)>=(-1) && (box["right"] as! Double)<=w+1 && (box["bottom"] as! Double)<=tab-2, "WebKit control clipped \(mode) \(width)x\(height) \(box) \(result["debug"]!) tab=\(tab)")
                    if box["circle"] as! Bool { precondition(abs(bw-bh)<1 && bw>=37, "WebKit noncircular key \(box)") }
                }
                states += 1
            }
        }
        window.setContentSize(NSSize(width:390,height:844));web.setFrameSize(NSSize(width:390,height:844))
        _ = try js(web, """
          delete document.body.dataset.callView;fitPhoneViewport();document.body.dataset.panel='phone';document.getElementById('incoming').hidden=true;
          document.getElementById('idleKeypad').hidden=false;document.getElementById('callControls').hidden=true;
          document.getElementById('callDuration').hidden=true;document.getElementById('call').hidden=false;
          document.getElementById('hangup').hidden=true;document.getElementById('deleteDigit').hidden=false;
          document.getElementById('number').value=''; true;
          """)
        spin(0.4)
        let stableKeys=try js(web, #"""
          (()=>{const key=document.querySelector('[data-dial="1"]'),other=document.querySelector('[data-dial="2"]');
            fitPhoneViewport();const width=other.offsetWidth;key.style.transform='scale(.9)';fitPhoneViewport();
            const stable=width===other.offsetWidth;key.style.transform='';fitPhoneViewport();return stable;})()
          """#)
        precondition(stableKeys as? Bool == true,"Press transform must not shrink WebKit dial layout")
        let semantics = try js(web, "({readOnly:number.readOnly,inputMode:number.inputMode,backspace:document.getElementById('deleteDigit').getBoundingClientRect().width})") as! [String:Any]
        precondition(semantics["readOnly"] as? Bool == true && semantics["inputMode"] as? String == "none" && (semantics["backspace"] as! Double)>=72)
        _ = try js(web, "document.querySelector('[data-dial=\"0\"]').dispatchEvent(new PointerEvent('pointerdown',{button:0,pointerId:1,clientX:0,clientY:0}));true")
        spin(0.6)
        _ = try js(web, "document.querySelector('[data-dial=\"0\"]').dispatchEvent(new PointerEvent('pointerup',{button:0,pointerId:1,clientX:0,clientY:0}));true")
        let zeroValue=try js(web, "number.value");precondition(zeroValue as? String == "+")
        // Offscreen WebKit uses reduced motion: verify the resting lens is
        // tied to the actual panel, independently of the pointer JS fixture.
        let tabResting = try js(web, """
          (()=>{const bar=document.querySelector('.bottom-tabs'),read=()=>new DOMMatrixReadOnly(getComputedStyle(bar,'::before').transform).e;
            const phone=read();document.body.dataset.panel='sms';const sms=read(),width=parseFloat(getComputedStyle(bar,'::before').width);
            document.body.dataset.panel='phone';return {phone,sms,width,restored:read()};})()
          """) as! [String:Any]
        precondition(abs(tabResting["phone"] as! Double)<1 && abs(tabResting["restored"] as! Double)<1 && abs((tabResting["sms"] as! Double)-(tabResting["width"] as! Double))<1,"WebKit resting tab lens does not match selected panel")
        var captured = false
        web.takeSnapshot(with: nil) { image, error in
            if let tiff=image?.tiffRepresentation,let bitmap=NSBitmapImageRep(data:tiff),let png=bitmap.representation(using:.png,properties:[:]) { try! png.write(to:URL(fileURLWithPath:CommandLine.arguments[2]));captured=true }
        }
        let snapshotDeadline=Date().addingTimeInterval(5)
        while !captured && Date()<snapshotDeadline { spin(0.02) }
        precondition(captured)
        _ = try js(web, #"""
          document.body.dataset.panel='sms';document.body.classList.add('conversation-open');
          document.getElementById('phonePanel').hidden=true;document.getElementById('smsPanel').hidden=false;
          document.getElementById('smsInbox').hidden=true;document.getElementById('smsCompose').hidden=false;
          document.getElementById('smsRecipient').hidden=true;document.getElementById('messageDetail').hidden=false;
          document.getElementById('messageHeading').textContent='10010';
          for(let i=0;i<30;i++){const e=document.createElement('div');e.className='bubble';e.textContent='用于内部滚动检查的示例短信';document.getElementById('messageBubble').append(e);}true;
          """#)
        spin(0.3)
        let headingCenter=try js(web,"(()=>{const r=document.getElementById('messageHeading').getBoundingClientRect();return r.x+r.width/2;})()") as! Double
        precondition(abs(headingCenter-195)<1,"Conversation heading must be centered in WebKit")
        _ = try js(web, "window.beforeScroll={header:document.getElementById('messageHeading').getBoundingClientRect().top,send:document.getElementById('sendButton').getBoundingClientRect().bottom};document.getElementById('messageDetail').scrollTop=10000;true")
        let scroll = try js(web, "({fixed:beforeScroll.header===document.getElementById('messageHeading').getBoundingClientRect().top&&beforeScroll.send===document.getElementById('sendButton').getBoundingClientRect().bottom,internal:document.getElementById('messageDetail').scrollTop>0,root:scrollY})") as! [String:Any]
        precondition(scroll["fixed"] as? Bool == true && scroll["internal"] as? Bool == true && scroll["root"] as? Int == 0)
        window.setContentSize(NSSize(width:390,height:430));web.setFrameSize(NSSize(width:390,height:430))
        _ = try js(web,"fitPhoneViewport();true");spin(0.3)
        let bottom = try js(web,"document.getElementById('sendButton').getBoundingClientRect().bottom") as! Double
        precondition(bottom<=430 && bottom>=38)
        print("{\"macWebKit\":true,\"phoneLayoutStates\":\(states),\"circularKeys\":true,\"readOnlyNoKeyboard\":true,\"longZeroPlus\":true,\"smsHeaderComposerFixed\":true,\"conversationHeadingCentered\":true,\"keyboardSizeComposerVisible\":true,\"iphoneRuntimeVerified\":false,\"networkRequests\":0,\"calls\":0}")
        web.stopLoading()
    }
}
'''

def main():
    raw=(ROOT/'index.html').read_bytes()
    html=raw.decode().replace('type="module"','type="text/javascript"')
    html=re.sub(r'<link\b[^>]*>', '', html) # Offline layout does not load icons or manifests.
    html=html.replace('</head>','<style>*,*::before{animation:none!important;transition:none!important}</style></head>') # Offscreen WebKit throttles animations; layout fixture uses reduced motion.
    html=re.sub(r"    import \{ (?:SimpleUser|UserAgent) \} from '[^']+';",'',html)
    html=html.replace('<script type="text/javascript">','<script type="text/javascript">\nclass SimpleUser {}\nconst UserAgent={};\nObject.defineProperty(document,\'visibilityState\',{configurable:true,get:()=>\'visible\'});\nwindow.fetch=async()=>new Response(\'{}\',{status:401,headers:{\'Content-Type\':\'application/json\'}});',1)
    with tempfile.TemporaryDirectory(prefix='sim-webkit-layout-') as directory:
        d=Path(directory);(d/'page.html').write_text(html);(d/'check.swift').write_text(SWIFT)
        build=subprocess.run(['swiftc','-parse-as-library',str(d/'check.swift'),'-framework','AppKit','-framework','WebKit','-o',str(d/'check')],capture_output=True,text=True)
        if build.returncode:raise RuntimeError(build.stderr)
        result=subprocess.run([str(d/'check'),str(d/'page.html'),str(ROOT/'ui-phone-webkit.png')],capture_output=True,text=True,timeout=45)
        if result.returncode:raise RuntimeError(result.stderr[-2500:])
        record=json.loads(result.stdout);record['dialSizeStableUnderPressTransform']=True;record['tabRestingSelectionRendered']=True;record['pageSha256']=hashlib.sha256(raw).hexdigest();print(json.dumps(record))
if __name__=='__main__':main()
