"""Real Codex app-server + the real plugin + a scripted model: paste a code in chat, in each permission mode."""
import json, os, re, subprocess, sys, threading, time, shutil
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
CODEX=os.environ["IAPI_CODEX_BIN"]; REPO=str(Path(__file__).resolve().parents[2]); VENV=str(Path(sys.executable).parent)
script=[]; seen=[]
class H(BaseHTTPRequestHandler):
    def log_message(self,*a): pass
    def do_GET(self): self.send_response(404); self.end_headers()
    def do_POST(self):
        body=json.loads(self.rfile.read(int(self.headers["content-length"])) or b"{}")
        if not self.path.endswith("/responses"): self.send_response(404); self.end_headers(); return
        seen.append(body)
        step=script.pop(0) if script and any(t.get("name")=="mcp__intelligent_api" for t in body.get("tools",[])) else {"text":'{"risk_level":"low","user_authorization":"high","outcome":"allow","rationale":"ok"}'} if script else {"text":"done"}
        n=len(seen); ev=[{"type":"response.created","response":{"id":f"r{n}"}}]
        if "text" in step: item={"type":"message","role":"assistant","id":f"m{n}","content":[{"type":"output_text","text":step["text"]}]}
        else: item={"type":"function_call","call_id":f"c{n}","name":step["name"],"arguments":json.dumps(step["args"]),**({"namespace":step["ns"]} if step.get("ns") else {})}
        ev+= [{"type":"response.output_item.done","item":item},{"type":"response.completed","response":{"id":f"r{n}","usage":{"input_tokens":1,"input_tokens_details":None,"output_tokens":1,"output_tokens_details":None,"total_tokens":2}}}]
        self.send_response(200); self.send_header("content-type","text/event-stream"); self.end_headers()
        for e in ev: self.wfile.write(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode())
srv=ThreadingHTTPServer(("127.0.0.1",0),H); threading.Thread(target=srv.serve_forever,daemon=True).start()
port=srv.server_port
def sh(home,*a,**k): return subprocess.run(a,env=env(home),text=True,capture_output=True,**k)
def env(home): return {"HOME":home,"CODEX_HOME":home+"/.codex","PATH":os.environ["PATH"],"NO_PROXY":"127.0.0.1,localhost","IAPI_LINK_RELAY":os.environ.get("IAPI_LINK_RELAY",""),"LANG":"ko_KR.UTF-8"}
def fresh(home):
    shutil.rmtree(home,ignore_errors=True); os.makedirs(home+"/.codex")
    sh(home,VENV+"/iapi-agent","connect-plugin")
    Path(home+"/.codex/config.toml").write_text(f'''model="mock-model"
model_provider="mock"
[model_providers.mock]
name="mock"
base_url="http://127.0.0.1:{port}/v1"
wire_api="responses"
request_max_retries=0
stream_max_retries=0
''')
    for a in (["marketplace","add",REPO],["add","intelligent-api@intelligent-api"]):
        r=sh(home,CODEX,"plugin",*a); assert r.returncode==0,r.stderr
def share(home):
    p=subprocess.Popen([VENV+"/iapi-agent","share","--name","mac-mini","--new-code"],env=env(home),text=True,stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
    out=[]; threading.Thread(target=lambda:[out.append(l) for l in p.stdout],daemon=True).start()
    for _ in range(200):
        m=re.search(r"iapi1[a-z2-7]{40,}","".join(out))
        if m: return p,out,m[0]
        time.sleep(.1)
    raise SystemExit("no code: "+"".join(out))
def turn(home,params,answer,code,ext=None,names=("mcp__intelligent_api","link_computer")):
    seen.clear(); log=[]
    p=subprocess.Popen([CODEX,"app-server"],env=env(home),cwd=home,text=True,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=open(home+"/codex.err","w"))
    def send(d): p.stdin.write(json.dumps(d)+"\n"); p.stdin.flush()
    def until(i=None,note=None):
        for l in p.stdout:
            m=json.loads(l)
            if "method" in m and "id" in m:
                pr=m["params"]; meta=pr.get("_meta") or {}
                kind="TOOL-APPROVAL" if meta.get("codex_approval_kind") else "OUR FORM"
                a=answer(kind,pr); log.append((m["method"],kind,(pr.get("message") or "")[:60].replace("\n"," "),json.dumps(pr.get("requestedSchema"))[:120],"->",a and a.get("action")))
                send({"id":m["id"],"result":a}); continue
            if i is not None and m.get("id")==i:
                if "error" in m: raise SystemExit(m)
                return m["result"]
            if note and m.get("method")==note: return m["params"]
    caps={"experimentalApi":True}
    if ext: caps["extensions"]=ext
    send({"id":1,"method":"initialize","params":{"clientInfo":{"name":"t","version":"0"},"capabilities":caps}}); until(1); send({"method":"initialized"})
    t=until_thread=None
    send({"id":2,"method":"thread/start","params":{"cwd":home,"threadSource":"user",**params}}); t=until(2)
    script[:]=[{"name":names[1],"ns":names[0],"args":{"code":code}},{"text":"done"}]
    send({"id":3,"method":"turn/start","params":{"threadId":t["thread"]["id"],"input":[{"type":"text","text":"이 코드로 intelligent-api를 연결해 줘: "+code}]}}); until(3)
    t0=time.time(); until(note="turn/completed"); dt=time.time()-t0
    p.kill(); p.wait()
    outs=[i for b in seen for i in b["input"] if i.get("type")=="function_call_output"]
    return log,outs,dt
if __name__=="__main__":
    a,b="/tmp/cx-mini","/tmp/cx-air"; fresh(a)
    def press(button):
        for _ in range(60):
            r=subprocess.run(["osascript","-e",'tell application "System Events" to tell (first process whose name is "osascript") to click button "%s" of window 1'%button],capture_output=True,text=True)
            if r.returncode==0: print("  PRESSED",button,flush=True); return
            time.sleep(.5)
        print("  could not press:",r.stderr[:300],flush=True)
    clicks={"full access":"Link","full access, no":"Cancel","ask for approval, yes":"Link"}
    yes=lambda k,p:{"action":"accept","content":{} if k=="TOOL-APPROVAL" else {"confirmed":True},"_meta":None}
    no=lambda k,p:{"action":"accept","content":{},"_meta":None} if k=="TOOL-APPROVAL" else {"action":"decline","content":None,"_meta":None}
    F={"openai/standard-form-input":{}}
    cases=[("ask for approval, yes",{"approvalPolicy":"on-request","sandbox":"workspace-write"},yes,None),
           ("ask for approval, no",{"approvalPolicy":"on-request","sandbox":"workspace-write"},no,None),
           ("approve for me, yes",{"approvalPolicy":"on-request","sandbox":"workspace-write","approvalsReviewer":"auto_review"},yes,None),
           ("full access",{"approvalPolicy":"never","sandbox":"danger-full-access"},yes,None),
           ("full access, app that shows forms",{"approvalPolicy":"never","sandbox":"danger-full-access"},yes,F)]
    cases=[cases[0],cases[3],("full access, no",cases[3][1],yes,None),("full access, nobody there",cases[3][1],yes,None)]
    only=sys.argv[1:] 
    for name,params,ans,ext in cases:
        if only and not name.startswith(tuple(only)): continue
        fresh(b); p,out,code=share(a)
        if name in clicks: threading.Thread(target=press,args=(clicks[name],),daemon=True).start()
        if name.endswith("there"): threading.Thread(target=lambda:(time.sleep(4),subprocess.run(["screencapture","-x","/tmp/window.png"])),daemon=True).start()
        log,outs,dt=turn(b,params,ans,code,ext)
        print("\n##",name,f"{dt:.1f}s"); [print("  asked:",*l) for l in log]
        for o in outs: print("  model got:",str(o["output"])[:420])
        if not outs: print("  no tool output; tools offered:",json.dumps([ (t.get("name"),[x.get("name") for x in t.get("tools",[])]) for t in seen[0].get("tools",[])])[:800] if seen else open(b+"/codex.err").read()[-800:])
        print("  link.json:",os.path.exists(b+"/.intelligent-api/link.json"))
        p.send_signal(2); p.wait(); print("  share said:",[l.strip()[:90] for l in out if "linked:" in l or "tried" in l])
        sh(a,VENV+"/iapi-agent","unshare",os.uname().nodename)
