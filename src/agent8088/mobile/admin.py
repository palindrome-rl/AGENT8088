"""The bridge's local admin listener and the pairing page.

Plain HTTP on 127.0.0.1 only. Every request must come from a loopback peer,
name this listener in its Host header (so a web page that points a foreign
host name at 127.0.0.1 gets nothing) and carry the admin key, which is random
per bridge start. The key is given to the person at the computer through two
user-only files in the bridge home:

    pairing.html          a redirect to http://127.0.0.1:<port>/pair?k=<key>
    bridge-runtime.json   {"pid", "admin_port", "admin_key", "mobile_port", ...}
                          (how `--stop` finds the running bridge)

The wire contract is docs/mobile/CONTRACT-V4-SECURE.md, section D.
"""
from __future__ import annotations

import hmac
import html as html_lib
import ipaddress
import json
import os
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import __version__, env

RUNTIME_NAME = "bridge-runtime.json"
PAIRING_PAGE_NAME = "pairing.html"
_BODY_LIMIT = 64 * 1024


def runtime_path() -> Path:
    return env.DESKTOP_HOME / RUNTIME_NAME


def read_runtime() -> dict | None:
    try:
        data = json.loads(runtime_path().read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


class EngineState:
    """Where Agent8088 is, as shown on the pairing page; lets the page set it."""

    def __init__(self, location: env.EngineLocation, on_change=None):
        self._lock = threading.Lock()
        self.location = location
        self.running_exe = location.exe  # what this bridge run actually uses (None: nothing yet)
        self.on_change = on_change
        self._versions: dict[str, str] = {}
        self._look_up_version(location.exe)

    def _look_up_version(self, exe: str | None) -> None:
        if not exe or exe in self._versions:
            return

        def work():
            version = env.agent_version(exe) or ""
            with self._lock:
                self._versions[exe] = version

        threading.Thread(target=work, daemon=True).start()

    def describe(self) -> dict:
        with self._lock:
            location = self.location
            version = self._versions.get(location.exe or "", "")
            restart = bool(location.exe and self.running_exe
                           and not _same_file(location.exe, self.running_exe))
        return {"path": location.path or (location.exe or ""), "found": location.found,
                "version": version, "how": location.how, "error": location.error,
                "restart_required": restart}

    def set_path(self, raw) -> tuple[bool, str]:
        exe, reason = env.validate_engine_path(raw)
        if exe is None:
            return False, reason
        path = str(raw).strip().strip('"').strip()
        env.save_state({"engine_path": path})
        with self._lock:
            self.location = env.EngineLocation(str(exe), "config", path)
        self._look_up_version(str(exe))
        env.log(f"bridge: Agent8088 location set on the pairing page: {path}")
        if self.on_change is not None:
            try:
                self.on_change(str(exe))
            except Exception as e:  # noqa: BLE001
                env.log(f"bridge: engine change handler failed: {e}")
        return True, ""


def _same_file(a: str, b: str) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


class AdminServer:
    def __init__(self, security, engine: EngineState, mobile_port: int, on_shutdown=None,
                 preferred_port: int | None = None):
        self.security = security      # may be None until the bridge itself runs (setup mode)
        self.engine = engine
        self.mobile_port = mobile_port
        self.on_shutdown = on_shutdown
        self.key = secrets.token_urlsafe(32)
        self._preferred = preferred_port or (mobile_port + 1)
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port = 0

    # ------------------------------------------------------------ lifecycle

    def start(self) -> None:
        admin = self

        class Handler(_AdminHandler):
            server_admin = admin

        class Server(ThreadingHTTPServer):
            daemon_threads = True
            allow_reuse_address = os.name != "nt"  # on Windows that flag would allow a port hijack

            def handle_error(self, request, client_address):  # a browser going away is not news
                pass

        candidates = [self._preferred + i for i in range(20) if 0 < self._preferred + i < 65536] + [0]
        failure: OSError | None = None
        for port in candidates:
            try:
                self._httpd = Server(("127.0.0.1", port), Handler)
                break
            except OSError as e:
                failure = e
        if self._httpd is None:
            raise failure if failure else OSError("no free loopback port for the admin listener")
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="bridge-admin",
                                        kwargs={"poll_interval": 0.25}, daemon=True)
        self._thread.start()
        self._write_files()
        env.log(f"bridge admin (this computer only) on 127.0.0.1:{self.port}; "
                f"pairing page: {env.DESKTOP_HOME / PAIRING_PAGE_NAME}")

    def stop(self) -> None:
        httpd, self._httpd = self._httpd, None
        thread, self._thread = self._thread, None
        if httpd is not None:
            try:
                httpd.shutdown()
                httpd.server_close()
            except Exception:  # noqa: BLE001
                pass
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5)
        for name in (RUNTIME_NAME,):
            try:
                (env.DESKTOP_HOME / name).unlink()
            except OSError:
                pass
        try:
            # The key in the redirect is dead now; leave a page that says what to do.
            env.write_text_atomic(env.DESKTOP_HOME / PAIRING_PAGE_NAME, _STOPPED_PAGE, private=True)
        except OSError:
            pass

    @property
    def running(self) -> bool:
        return self._httpd is not None

    @property
    def pair_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/pair?k={self.key}"

    def _write_files(self) -> None:
        runtime = {"pid": os.getpid(), "admin_port": self.port, "admin_key": self.key,
                   "mobile_port": self.mobile_port, "version": __version__,
                   "fingerprint": self.security.fingerprint if self.security else "",
                   "started_at": time.time()}
        env.write_text_atomic(env.DESKTOP_HOME / RUNTIME_NAME, json.dumps(runtime, indent=2), private=True)
        url = html_lib.escape(self.pair_url, quote=True)
        redirect = (f'<!DOCTYPE html><meta charset="utf-8"><title>Pair Agent8088 Mobile</title>'
                    f'<meta http-equiv="refresh" content="0; url={url}">'
                    f'<a href="{url}">Open the pairing page</a>\n')
        env.write_text_atomic(env.DESKTOP_HOME / PAIRING_PAGE_NAME, redirect, private=True)

    def refresh_files(self) -> None:
        """Rewrite the runtime file (the fingerprint is known once the bridge runs)."""
        if self.running:
            self._write_files()

    # ------------------------------------------------------------ answers

    def state(self) -> dict:
        security = self.security
        base = {"bridge_id": "", "name": "", "version": __version__, "port": self.mobile_port,
                "fingerprint": "", "interfaces": [], "pairing": None, "devices": [],
                "engine": self.engine.describe(), "paired": None, "ready": False}
        if security is None:
            from .security import host_name
            base["name"] = host_name()
            return base
        base.update({"bridge_id": security.bridge_id, "name": security.name,
                     "fingerprint": security.fingerprint, "pairing": security.pairing(mint=True),
                     "interfaces": security.interfaces(), "devices": security.devices(),
                     "paired": security.last_paired(), "ready": True})
        return base


_STOPPED_PAGE = ('<!DOCTYPE html><meta charset="utf-8"><title>Pair Agent8088 Mobile</title>'
                 '<body style="font-family:system-ui;background:#0E1116;color:#F4F7FC;padding:40px">'
                 '<h1>Pair Agent8088 Mobile</h1><p>The bridge is not running. Start it '
                 '(start-bridge), then open this page again.</p></body>\n')


class _AdminHandler(BaseHTTPRequestHandler):
    server_admin: AdminServer
    protocol_version = "HTTP/1.1"
    timeout = 15  # a slow or silent local client cannot hold a thread for long

    def log_message(self, *args):  # request lines carry ?k=: never log them
        pass

    # -- gate --

    def _allowed(self) -> bool:
        admin = self.server_admin
        try:
            if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                return False
        except ValueError:
            return False
        host = (self.headers.get("Host") or "").strip().lower()
        if host not in (f"127.0.0.1:{admin.port}", f"localhost:{admin.port}"):
            return False
        origin = (self.headers.get("Origin") or "").strip().lower()
        if origin and origin not in (f"http://127.0.0.1:{admin.port}", f"http://localhost:{admin.port}"):
            return False
        query = parse_qs(urlsplit(self.path).query)
        offered = [self.headers.get("X-Admin-Key") or ""] + query.get("k", [])
        expected = admin.key.encode("ascii")
        ok = False
        for candidate in offered:
            if candidate and hmac.compare_digest(candidate.encode("utf-8", "surrogateescape"), expected):
                ok = True
        return ok

    def _send(self, status: int, body: bytes, content_type: str, extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Connection", "close")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def _json(self, status: int, payload) -> None:
        self._send(status, json.dumps(payload).encode("utf-8"), "application/json")

    def _body(self) -> dict | None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return None
        if length < 0 or length > _BODY_LIMIT:
            return None
        raw = self.rfile.read(length) if length else b""
        if not raw.strip():
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None
        return data if isinstance(data, dict) else None

    # -- routes --

    def do_GET(self):  # noqa: N802
        if not self._allowed():
            return self._json(403, {"error": "forbidden"})
        admin = self.server_admin
        path = urlsplit(self.path).path
        if path == "/pair":
            return self._send(200, PAIR_PAGE.encode("utf-8"), "text/html; charset=utf-8", {
                "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; "
                                           "style-src 'unsafe-inline'; connect-src 'self'; "
                                           "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"})
        if path == "/admin/state":
            return self._json(200, admin.state())
        return self._json(404, {"error": "no such admin page"})

    def do_POST(self):  # noqa: N802
        if not self._allowed():
            return self._json(403, {"error": "forbidden"})
        admin = self.server_admin
        security = admin.security
        path = urlsplit(self.path).path
        body = self._body()
        if body is None:
            return self._json(400, {"error": "the request body is not a JSON object"})
        parts = [p for p in path.split("/") if p]
        if path == "/admin/shutdown":
            self._json(200, {"ok": True})
            if admin.on_shutdown is not None:
                threading.Thread(target=admin.on_shutdown, daemon=True).start()
            return None
        if path == "/admin/engine":
            ok, reason = admin.engine.set_path(body.get("path"))
            if not ok:
                return self._json(400, {"error": reason})
            return self._json(200, {"ok": True, "engine": admin.engine.describe()})
        if security is None:
            return self._json(409, {"error": "the bridge is not running yet: set the Agent8088 folder first"})
        if path == "/admin/pairing/new":
            ip = body.get("ip")
            if ip is not None and not isinstance(ip, str):
                return self._json(400, {"error": "ip must be text"})
            if ip and not security.select_interface(ip):
                return self._json(400, {"error": "that address is not one of this computer's"})
            return self._json(200, security.new_pairing())
        if path == "/admin/devices/revoke-all":
            return self._json(200, {"ok": True, "revoked": security.revoke_all()})
        if len(parts) == 4 and parts[:2] == ["admin", "devices"] and parts[3] == "revoke":
            if not security.revoke(parts[2]):
                return self._json(404, {"error": "no such device"})
            return self._json(200, {"ok": True})
        return self._json(404, {"error": "no such admin action"})


PAIR_PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>Pair Agent8088 Mobile</title>
<style>
:root{--bg:#0E1116;--panel:#171D27;--accent:#00E5FF;--text:#F4F7FC;--dim:#9AA6B8;--line:#263041;--bad:#FF6B6B;--good:#3DDC97}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:15px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
main{max-width:980px;margin:0 auto;padding:32px 20px 60px}
h1{font-size:28px;margin:0 0 4px}h1 span{color:var(--accent)}
h2{font-size:13px;letter-spacing:.08em;text-transform:uppercase;color:var(--dim);margin:0 0 12px}
.sub{color:var(--dim);margin:0 0 24px}
.grid{display:grid;grid-template-columns:minmax(300px,380px) 1fr;gap:20px}
@media(max-width:800px){.grid{grid-template-columns:1fr}}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:20px;margin-bottom:20px}
canvas{display:block;width:100%;max-width:340px;height:auto;margin:0 auto;border-radius:10px;background:#fff;image-rendering:pixelated}
.count{text-align:center;margin-top:12px;color:var(--dim)}.count b{color:var(--accent);font-variant-numeric:tabular-nums}
ol{margin:0;padding-left:20px}ol li{margin:6px 0}
.banner{display:none;border:1px solid var(--good);color:var(--good);border-radius:10px;padding:10px 14px;margin-bottom:16px;font-weight:600}
.warn{display:none;border:1px solid var(--bad);color:var(--bad);border-radius:10px;padding:10px 14px;margin-bottom:16px}
button{background:transparent;color:var(--accent);border:1px solid var(--accent);border-radius:8px;padding:6px 12px;font:inherit;cursor:pointer}
button:hover{background:rgba(0,229,255,.12)}button.danger{color:var(--bad);border-color:var(--bad)}
button.danger:hover{background:rgba(255,107,107,.12)}
select,input[type=text]{width:100%;background:var(--bg);color:var(--text);border:1px solid var(--line);border-radius:8px;padding:8px 10px;font:inherit}
select:focus,input:focus,button:focus-visible{outline:2px solid var(--accent);outline-offset:1px}
.row{display:flex;gap:10px;align-items:center;justify-content:space-between;padding:10px 0;border-top:1px solid var(--line)}
.row:first-of-type{border-top:0}.row .who{min-width:0}.row .name{font-weight:600;overflow-wrap:anywhere}
.small{color:var(--dim);font-size:13px}.mono{font-family:ui-monospace,Consolas,Menlo,monospace}
.kv{display:grid;grid-template-columns:auto 1fr;gap:4px 14px}.kv div:nth-child(odd){color:var(--dim)}
.kv div{overflow-wrap:anywhere}.inline{display:flex;gap:8px;margin-top:10px}.inline input{flex:1}
.msg{margin-top:8px;font-size:13px;min-height:1.2em}.msg.bad{color:var(--bad)}.msg.good{color:var(--good)}
#chooser{display:none;margin-top:14px}
</style></head>
<body><main>
<h1>Pair <span>Agent8088 Mobile</span></h1>
<p class="sub" id="computer">This computer</p>
<div class="warn" id="offline">This page lost contact with the bridge. Start the bridge again and reopen pairing.html.</div>
<div class="banner" id="paired"></div>
<div class="grid">
 <div>
  <div class="panel">
   <h2>Pairing code</h2>
   <canvas id="qr" width="340" height="340" aria-label="Pairing QR code"></canvas>
   <div class="count" id="count">Preparing a code&hellip;</div>
   <div id="chooser">
    <label class="small" for="iface">Network the phone is on</label>
    <select id="iface"></select>
   </div>
   <div class="inline" style="justify-content:center"><button id="renew" type="button">New code</button></div>
  </div>
 </div>
 <div>
  <div class="panel">
   <h2>How to pair</h2>
   <ol>
    <li>Open Agent8088 Mobile on the iPhone</li>
    <li>Tap Scan pairing code</li>
    <li>Point it at this code</li>
   </ol>
   <p class="small">The code works once and is replaced automatically when it expires or has been used.
   The phone and this computer must be on the same network (or the same VPN).</p>
  </div>
  <div class="panel">
   <h2>Paired devices</h2>
   <div id="devices"><div class="small">No phone is paired yet.</div></div>
  </div>
  <div class="panel">
   <h2>This computer</h2>
   <div class="kv">
    <div>Certificate</div><div class="mono" id="fp">&ndash;</div>
    <div>Addresses</div><div class="mono" id="urls">&ndash;</div>
    <div>Agent8088</div><div id="engine">&ndash;</div>
    <div>Bridge</div><div id="version">&ndash;</div>
   </div>
   <div class="inline">
    <input type="text" id="enginePath" placeholder="Folder where Agent8088 is installed" autocomplete="off" spellcheck="false">
    <button id="engineSet" type="button">Use this folder</button>
   </div>
   <div class="msg" id="engineMsg"></div>
  </div>
 </div>
</div>
</main>
<script>
(function(){
"use strict";
var key=new URLSearchParams(location.search).get("k")||"";
var $=function(id){return document.getElementById(id)};
var loaded=Date.now()/1000, expiresAt=0, lastToken="", failures=0, busy=false, pairedAt=0;
function api(method,path,body){
  return fetch(path,{method:method,cache:"no-store",headers:{"X-Admin-Key":key,"Content-Type":"application/json"},
    body:body===undefined?undefined:JSON.stringify(body)})
   .then(function(r){return r.json().then(function(j){return {ok:r.ok,data:j}})});
}
function drawQR(matrix){
  var c=$("qr"),ctx=c.getContext("2d"),n=matrix.length;
  ctx.fillStyle="#fff";ctx.fillRect(0,0,c.width,c.height);
  if(!n){ctx.fillStyle="#0E1116";ctx.font="14px system-ui";ctx.textAlign="center";
    ctx.fillText("QR code unavailable",c.width/2,c.height/2);return}
  var cell=Math.max(1,Math.floor(Math.min(1020,Math.max(340,n*6))/n)),size=cell*n;
  if(c.width!==size){c.width=size;c.height=size}
  ctx.fillStyle="#fff";ctx.fillRect(0,0,size,size);ctx.fillStyle="#000";
  for(var y=0;y<n;y++){var row=matrix[y];for(var x=0;x<n;x++){if(row[x])ctx.fillRect(x*cell,y*cell,cell,cell)}}
}
function ago(t){
  if(!t)return "never";var s=Math.max(0,Date.now()/1000-t);
  if(s<90)return "just now";if(s<5400)return Math.round(s/60)+" min ago";
  if(s<129600)return Math.round(s/3600)+" h ago";return new Date(t*1000).toLocaleDateString();
}
function el(tag,cls,text){var e=document.createElement(tag);if(cls)e.className=cls;if(text!==undefined)e.textContent=text;return e}
function renderDevices(list){
  var box=$("devices");box.textContent="";
  if(!list.length){box.appendChild(el("div","small","No phone is paired yet."));return}
  list.forEach(function(d){
    var row=el("div","row"),who=el("div","who");
    who.appendChild(el("div","name",d.name));
    who.appendChild(el("div","small","Last seen "+ago(d.last_seen)+(d.last_ip?" from "+d.last_ip:"")));
    var b=el("button","danger","Revoke");b.type="button";
    b.addEventListener("click",function(){
      if(!confirm("Remove "+d.name+"? It will have to scan a pairing code again."))return;
      api("POST","/admin/devices/"+encodeURIComponent(d.id)+"/revoke",{}).then(refresh,refresh);
    });
    row.appendChild(who);row.appendChild(b);box.appendChild(row);
  });
}
function renderChooser(list){
  var box=$("chooser"),sel=$("iface");
  if(list.length<2){box.style.display="none";return}
  box.style.display="block";
  var sig=list.map(function(i){return i.ip+(i.selected?"*":"")}).join(",");
  if(sel.dataset.sig===sig)return;sel.dataset.sig=sig;sel.textContent="";
  list.forEach(function(i){var o=el("option","",i.ip+"  –  "+i.label);o.value=i.ip;o.selected=!!i.selected;sel.appendChild(o)});
}
function tick(){
  if(!expiresAt){return}
  var left=Math.max(0,Math.ceil(expiresAt-Date.now()/1000));
  var c=$("count");c.textContent="";
  if(left<=0){c.textContent="Getting a new code…";refresh();return}
  c.appendChild(document.createTextNode("This code expires in "));
  c.appendChild(el("b","",Math.floor(left/60)+":"+("0"+left%60).slice(-2)));
}
function render(s){
  $("offline").style.display="none";
  $("computer").textContent=s.name?("Computer: "+s.name):"This computer";
  var fp=(s.fingerprint||"").slice(0,16).toUpperCase().replace(/(.{4})(?=.)/g,"$1 ");
  $("fp").textContent=fp?fp+" …":"–";
  $("version").textContent="Agent8088 mobile bridge "+s.version+", port "+s.port;
  var e=s.engine||{},et=$("engine");et.textContent="";
  if(e.found){et.appendChild(document.createTextNode(e.path+(e.version?"  ("+e.version+")":"")));
    if(e.restart_required)et.appendChild(el("div","small","Restart the bridge to use this location."));}
  else{et.appendChild(el("span","",e.error||"Agent8088 was not found"));et.firstChild.style.color="var(--bad)"}
  renderDevices(s.devices||[]);renderChooser(s.interfaces||[]);
  var p=s.pairing;
  if(p&&p.payload){
    $("urls").textContent=(p.payload.urls||[]).join("  ")||"no network address found";
    if(p.payload.pt!==lastToken){lastToken=p.payload.pt;drawQR(p.matrix||[])}
    expiresAt=Date.now()/1000+p.expires_in;tick();
  }else{
    expiresAt=0;lastToken="";drawQR([]);
    $("count").textContent=s.ready?"No code available":"Waiting for Agent8088: set its folder on the right";
  }
  var banner=$("paired");
  if(s.paired&&s.paired.at>=loaded-2){
    if(s.paired.at!==pairedAt){pairedAt=s.paired.at}
    banner.textContent="Paired: "+s.paired.name;banner.style.display="block";
  }
}
function refresh(){
  if(busy)return;busy=true;
  api("GET","/admin/state").then(function(r){busy=false;if(r.ok){failures=0;render(r.data)}else{fail()}},
    function(){busy=false;fail()});
}
function fail(){failures++;if(failures>=3){$("offline").style.display="block";$("count").textContent="";expiresAt=0}}
$("renew").addEventListener("click",function(){api("POST","/admin/pairing/new",{}).then(refresh,refresh)});
$("iface").addEventListener("change",function(){
  api("POST","/admin/pairing/new",{ip:$("iface").value}).then(function(){$("iface").dataset.sig="";refresh()},refresh)});
$("engineSet").addEventListener("click",function(){
  var m=$("engineMsg");m.className="msg";m.textContent="Checking…";
  api("POST","/admin/engine",{path:$("enginePath").value}).then(function(r){
    if(r.ok){m.className="msg good";m.textContent="Agent8088 found. "+(r.data.engine&&r.data.engine.restart_required?"Restart the bridge to use it.":"Saved.");refresh()}
    else{m.className="msg bad";m.textContent=r.data.error||"That folder could not be used."}
  },function(){m.className="msg bad";m.textContent="The bridge did not answer."});
});
refresh();setInterval(refresh,2000);setInterval(tick,1000);
})();
</script>
</body></html>
"""
