#!/usr/bin/env python3
"""Runs INSIDE assistant-call (CDP is loopback-only there).
Usage: orchestrate.py warm|start|stop
warm:  wait Call button, inject bridge, verify ws open, print WARM.
       No live call opened (warm standby, no usage burn).
start: prime Coco, click Call, wait connected, print READY.
stop:  click hangup (container/page stay warm)."""
import json, sys, time, urllib.request, websocket

t0 = time.time()
def stamp(*a): print("t+%.2f" % (time.time() - t0), *a, flush=True)

tabs = json.load(urllib.request.urlopen("http://127.0.0.1:9222/json/list", timeout=5))
page = [t for t in tabs if t["url"].startswith("https://muse.ai")][0]
ws = websocket.create_connection(page["webSocketDebuggerUrl"], timeout=30)
_i = [0]
def ev(expr):
    _i[0] += 1
    ws.send(json.dumps({"id": _i[0], "method": "Runtime.evaluate",
        "params": {"expression": expr, "returnByValue": True,
                   "awaitPromise": True}}))
    while True:
        m = json.loads(ws.recv())
        if m.get("id") == _i[0]:
            res = m.get("result", {})
            if "exceptionDetails" in res:
                return "EXC " + json.dumps(res["exceptionDetails"])[:300]
            return res.get("result", {}).get("value")

STATE = "JSON.stringify(window.__assistantBridge,(k,v)=>k==='wsObj'?undefined:v)"
CALL_BTN = ("(()=>{const b=[...document.querySelectorAll('button')]"
            ".find(x=>(x.getAttribute('aria-label')||x.innerText)==='Call');"
            "return b?'found':document.title})()")
CLICK_CALL = ("(()=>{const b=[...document.querySelectorAll('button')]"
              ".find(x=>(x.getAttribute('aria-label')||x.innerText)==='Call');"
              "if(b){b.click();return 'clicked'}return 'not found'})()")
mode = sys.argv[1] if len(sys.argv) > 1 else "start"

if mode == "stop":
    stamp("hangup:", ev(
        "(()=>{const bs=[...document.querySelectorAll('button')];"
        "const b=bs.find(x=>/end|hang|leave/i.test(x.getAttribute('aria-label')||''));"
        "if(b){b.click();return 'clicked'}return 'none'})()"))
    sys.exit(0)

deadline = time.time() + 75
if mode == "warm-reload":
    # fresh page per call: stale mic/track after a call breaks turn-taking
    ev("location.reload()"); time.sleep(1)
    mode = "warm"
while time.time() < deadline:
    if ev(CALL_BTN) == "found": break
    time.sleep(0.5)
else:
    print("FAIL no Call button"); sys.exit(1)
stamp("call-button found")

def ensure_injected():
    st = ev(STATE) or ""
    if '"version":6' not in st and st not in ("", "undefined"):
        stamp("stale inject, reloading page")
        ev("location.reload()")
        for _ in range(60):
            time.sleep(0.5)
            if ev(CALL_BTN) == "found": break
        st = ""
    if '"ws":"open"' not in st:
        stamp("inject:", ev(open("/bridge/inject.js").read()))
        for _ in range(40):
            st = ev(STATE) or ""
            if '"ws":"open"' in st: break
            time.sleep(0.25)
    stamp("bridge:", st)
    return st

if mode == "warm":
    st = ensure_injected()
    if '"ws":"open"' in st:
        print("WARM", st, flush=True); sys.exit(0)
    print("FAIL warm", st); sys.exit(1)

# start: prime assistant as Coco (not audible; caller on hold message)
try:
    prime = open("/bridge/coco-prime.txt").read().strip()
    js = ("(()=>{const t=%s;"
          "const el=document.querySelector('textarea,[contenteditable=true]');"
          "if(!el)return 'no composer';el.focus();"
          "if(el.tagName==='TEXTAREA'){const s=Object.getOwnPropertyDescriptor("
          "HTMLTextAreaElement.prototype,'value').set;s.call(el,t);"
          "el.dispatchEvent(new Event('input',{bubbles:true}));}"
          "else{document.execCommand('insertText',false,t);}"
          "return 'filled '+el.tagName})()") % json.dumps(prime)
    stamp("prime-fill:", ev(js))
    time.sleep(0.3)
    stamp("prime-send:", ev(
        "(()=>{const bs=[...document.querySelectorAll('button')];"
        "const b=bs.find(x=>/send/i.test(x.getAttribute('aria-label')||''));"
        "if(b){b.click();return 'clicked send'}"
        "const el=document.querySelector('textarea,[contenteditable=true]');"
        "if(el){el.dispatchEvent(new KeyboardEvent('keydown',"
        "{key:'Enter',code:'Enter',bubbles:true}));return 'enter'}"
        "return 'none'})()"))
    time.sleep(1.0)  # let prime register before call opens
except Exception as e:
    stamp("prime failed:", type(e).__name__)
st0 = ensure_injected()
try: base = json.loads(st0)
except Exception: base = {}
base_tracks = set(base.get("tracks") or [])
base_out = base.get("outBytes", 0)
stamp("click:", ev(CLICK_CALL))
retries = 0
while time.time() < deadline:
    st = ev(STATE) or ""
    try: d = json.loads(st)
    except Exception: d = {}
    new_track = bool(set(d.get("tracks") or []) - base_tracks)
    if d.get("gum") and new_track:
        stamp("READY", st); sys.exit(0)
    if retries < 3 and time.time() > t0 + 8 + retries * 8:
        retries += 1
        stamp("reclick:", ev(CLICK_CALL))
    time.sleep(0.2)
print("FAIL not connected", st)
sys.exit(1)
