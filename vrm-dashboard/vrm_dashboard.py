#!/usr/bin/env python3
"""
VRM custom dashboard - local server + API proxy.

Why a server (and not just an HTML file)?
  - The VRM API does not send permissive CORS headers, so a browser page
    cannot call vrmapi.victronenergy.com directly. This tiny server proxies
    the calls.
  - Your access token stays here on the server side and is never exposed to
    the browser / front-end.

Setup (one time):
  1. In VRM: Preferences -> Integrations -> Access tokens -> create a
     "Personal access token". Copy it.
  2. Run:
        export VRM_TOKEN="paste-your-token-here"
        python3 vrm_dashboard.py
  3. Open the URL it prints (default http://localhost:8787).

Environment variables:
  VRM_TOKEN       (required)  your VRM personal access token
  VRM_SITE        (optional)  installation id. Default: 931375
  VRM_TOKEN_KIND  (optional)  "Token" (personal access token, default) or "Bearer"
  PORT            (optional)  default 8787
"""

import json
import os
import signal
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

VRM_BASE = "https://vrmapi.victronenergy.com/v2"
HERE = Path(__file__).resolve().parent

TOKEN = os.environ.get("VRM_TOKEN", "").strip()
SITE = os.environ.get("VRM_SITE", "931375").strip()
TOKEN_KIND = os.environ.get("VRM_TOKEN_KIND", "Token").strip()
PORT = int(os.environ.get("PORT", "8787"))  # 0 = let the OS pick a free port

# Cerbo GX direct MQTT bridge
CERBO_HOST = os.environ.get("CERBO_HOST", "192.168.0.55")
CERBO_MQTT_PORT = int(os.environ.get("CERBO_MQTT_PORT", "1883"))
CERBO_PORTAL_ID = os.environ.get("CERBO_PORTAL_ID", "c0619abb114f")

_live_cache: dict = {}
_live_lock = threading.Lock()
_live_connected = False
_mqtt_client = None  # set once the bridge starts; used for shore-limit and Orion writes

SHORE_LIMIT_MAX_A = 50.0

# Orion XS DC-DC charger. Venus OS lists it as com.victronenergy.alternator in
# its charger modes and com.victronenergy.dcdc otherwise; /Mode is 1 = on, 4 = off.
ORION_INSTANCE = os.environ.get("ORION_INSTANCE", "278").strip()
ORION_MODE_ON, ORION_MODE_OFF = 1, 4


def _mqtt_bridge_start():
    try:
        import paho.mqtt.client as pmqtt
    except ImportError:
        print("paho-mqtt not installed — live data unavailable", file=sys.stderr)
        return

    prefix = f"N/{CERBO_PORTAL_ID}/"

    def on_connect(c, u, *_):  # works with paho callback API v1 and v2
        global _live_connected
        _live_connected = True
        c.subscribe(f"N/{CERBO_PORTAL_ID}/#")
        c.publish(f"R/{CERBO_PORTAL_ID}/keepalive", "")

    def on_disconnect(c, u, *_):
        global _live_connected
        _live_connected = False

    def on_message(c, u, msg):
        if not msg.topic.startswith(prefix):
            return
        path = msg.topic[len(prefix):]
        if not msg.payload:  # empty payload = device went away (e.g. Skylla off shore power)
            with _live_lock:
                _live_cache.pop(path, None)
            return
        try:
            val = json.loads(msg.payload).get("value")
            with _live_lock:
                _live_cache[path] = val
        except Exception:
            pass

    try:  # paho-mqtt 2.x
        client = pmqtt.Client(pmqtt.CallbackAPIVersion.VERSION2,
                              client_id="vrm_dash_bridge", clean_session=True)
    except AttributeError:  # paho-mqtt 1.x
        client = pmqtt.Client(client_id="vrm_dash_bridge", clean_session=True)
    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.on_message = on_message
    global _mqtt_client
    _mqtt_client = client

    def keepalive_loop():
        while True:
            time.sleep(25)
            if _live_connected:
                try:
                    client.publish(f"R/{CERBO_PORTAL_ID}/keepalive", "")
                except Exception:
                    pass

    def run_loop():
        threading.Thread(target=keepalive_loop, daemon=True).start()
        while True:
            try:
                client.connect(CERBO_HOST, CERBO_MQTT_PORT, 60)
                client.loop_forever()
            except Exception as e:
                print(f"MQTT bridge: {e}", file=sys.stderr)
            time.sleep(5)

    threading.Thread(target=run_loop, daemon=True).start()

# Auto-stop: when enabled, the page sends heartbeats and the server shuts itself
# down a few seconds after they stop (i.e. the browser tab was closed). It still
# survives a page refresh, since that gap is shorter than IDLE_TIMEOUT.
AUTOSTOP = os.environ.get("VRM_AUTOSTOP") == "1"
IDLE_TIMEOUT = float(os.environ.get("VRM_IDLE_TIMEOUT", "10"))  # seconds of silence => stop
STARTUP_GRACE = 45.0  # seconds to wait for the first heartbeat before giving up
STATE = {"last_beat": time.time(), "beat_seen": False, "started": time.time()}
URL_FILE = HERE / ".vrm_url"

# Endpoints the front-end is allowed to ask for, mapped to the real VRM path.
# Add more here if you want to surface additional widgets.
ALLOWED = {
    "diagnostics": f"/installations/{SITE}/diagnostics",
    "stats":       f"/installations/{SITE}/stats",
    "overallstats": f"/installations/{SITE}/overallstats",
    "system-overview": f"/installations/{SITE}/system-overview",
}


def build_ssl_context() -> ssl.SSLContext:
    """
    Build a verifying SSL context that works across setups.
      - VRM_INSECURE=1 disables verification (escape hatch; not recommended).
      - VRM_CA_FILE=/path/to/cacert.pem uses an explicit CA bundle.
      - else prefer certifi if installed, otherwise the system default.
    """
    if os.environ.get("VRM_INSECURE") == "1":
        return ssl._create_unverified_context()
    ca = os.environ.get("VRM_CA_FILE", "").strip()
    if ca:
        return ssl.create_default_context(cafile=ca)
    try:
        import certifi  # type: ignore
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


SSL_CTX = build_ssl_context()


def vrm_get(path: str, query: str = "") -> tuple[int, bytes]:
    """Call the VRM API with the token header. Returns (status, body bytes)."""
    url = f"{VRM_BASE}{path}"
    if query:
        url += "?" + query
    req = urllib.request.Request(url, method="GET")
    # VRM quirk: header name is X-Authorization, value is "Token <tok>" or "Bearer <tok>"
    req.add_header("X-Authorization", f"{TOKEN_KIND} {TOKEN}")
    req.add_header("Accept", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30, context=SSL_CTX) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except urllib.error.URLError as e:
        reason = str(getattr(e, "reason", e))
        hint = ""
        if "CERTIFICATE_VERIFY_FAILED" in reason:
            hint = (" | macOS fix: run the python.org cert installer once, e.g. "
                    "\"/Applications/Python 3.13/Install Certificates.command\", "
                    "or set VRM_CA_FILE, or (last resort) VRM_INSECURE=1")
        msg = json.dumps({"success": False, "error": f"network error: {reason}{hint}"})
        return 502, msg.encode()


class QuietServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError)):
            return
        super().handle_error(request, client_address)


def shore_limits() -> dict:
    """{"<vebus instance>": {"limit": A, "adjustable": 0|1|None}} from the live cache."""
    out = {}
    with _live_lock:
        for k, v in _live_cache.items():
            p = k.split("/")
            if len(p) == 5 and p[0] == "vebus" and p[2:] == ["Ac", "ActiveIn", "CurrentLimit"]:
                adj = _live_cache.get(f"vebus/{p[1]}/Ac/ActiveIn/CurrentLimitIsAdjustable")
                out[p[1]] = {"limit": v, "adjustable": adj}
    return out


def shore_limit_write(body: bytes):
    """Set a MultiPlus AC input current limit by publishing a W/ topic on the
    Cerbo's MQTT broker, the same connection /api/live reads from. This avoids
    the browser talking to Node-RED on https://<cerbo>:1881, whose self-signed
    certificate makes Chrome drop the request with no answer."""
    try:
        b = json.loads(body or b"{}")
        inst = int(b.get("instance"))
        limit = float(b.get("limit"))
    except Exception:
        return 400, {"ok": False, "error": "need instance and a numeric limit"}
    if limit != limit:  # NaN
        return 400, {"ok": False, "error": "need a numeric limit"}
    units = shore_limits()
    if str(inst) not in units:
        return 404, {"ok": False, "error": f"MultiPlus {inst} is not reporting"}
    if units[str(inst)]["adjustable"] == 0:
        return 409, {"ok": False, "error": "unit is locked: set 'Overruled by remote' in VEConfigure"}
    if not (_mqtt_client and _live_connected):
        return 503, {"ok": False, "error": "tablet is not connected to the Cerbo"}
    limit = max(0.0, min(SHORE_LIMIT_MAX_A, round(limit * 2) / 2))
    topic = f"W/{CERBO_PORTAL_ID}/vebus/{inst}/Ac/ActiveIn/CurrentLimit"
    try:
        info = _mqtt_client.publish(topic, json.dumps({"value": limit}), qos=0)
        if getattr(info, "rc", 0) != 0:
            return 503, {"ok": False, "error": f"MQTT publish failed (rc {info.rc})"}
    except Exception as e:
        return 503, {"ok": False, "error": f"MQTT publish failed: {e}"}
    print(f"shore limit: vebus {inst} -> {limit} A", file=sys.stderr)
    return 200, {"ok": True, "instance": inst, "limit": limit}


def orion_state():
    """(service, mode) for the Orion XS, from whichever service it reports under."""
    with _live_lock:
        for svc in ("alternator", "dcdc"):
            mode = _live_cache.get(f"{svc}/{ORION_INSTANCE}/Mode")
            if mode is not None:
                return svc, mode
    return None, None


def orion_write(body: bytes):
    """Switch the Orion XS on or off by publishing W/<portal>/<svc>/<inst>/Mode."""
    try:
        on = json.loads(body or b"{}").get("on")
    except Exception:
        on = None
    if not isinstance(on, bool):
        return 400, {"ok": False, "error": "need {\"on\": true|false}"}
    svc, _ = orion_state()
    if svc is None:
        return 404, {"ok": False, "error": f"Orion {ORION_INSTANCE} is not reporting a mode"}
    if not (_mqtt_client and _live_connected):
        return 503, {"ok": False, "error": "tablet is not connected to the Cerbo"}
    mode = ORION_MODE_ON if on else ORION_MODE_OFF
    topic = f"W/{CERBO_PORTAL_ID}/{svc}/{ORION_INSTANCE}/Mode"
    try:
        info = _mqtt_client.publish(topic, json.dumps({"value": mode}), qos=0)
        if getattr(info, "rc", 0) != 0:
            return 503, {"ok": False, "error": f"MQTT publish failed (rc {info.rc})"}
    except Exception as e:
        return 503, {"ok": False, "error": f"MQTT publish failed: {e}"}
    print(f"orion: {svc} {ORION_INSTANCE} mode -> {mode}", file=sys.stderr)
    return 200, {"ok": True, "service": svc, "instance": int(ORION_INSTANCE), "mode": mode}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # log errors only; 2xx/3xx polling floods vrm.log
        if fmt.startswith('"%s" %s') and len(args) >= 2 and str(args[1])[:1] in "23":
            return
        sys.stderr.write("  %s\n" % (fmt % args))

    def _send(self, status, body, ctype):
        try:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass  # browser gave up (fetch timeout / tab reload) — harmless

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/heartbeat":
            STATE["last_beat"] = time.time()
            STATE["beat_seen"] = True
            return self._send(200, b"ok", "text/plain")

        if path in ("/", "/index.html"):
            html = (HERE.parent / "MyDashboard.html").read_bytes()
            return self._send(200, html, "text/html; charset=utf-8")

        if path == "/manifest.json":
            manifest = json.dumps({
                "name": "Sunset Serenade",
                "short_name": "OA 423",
                "description": "QA 423 vessel dashboard",
                "start_url": "/",
                "display": "fullscreen",
                "background_color": "#06101e",
                "theme_color": "#06101e",
                "orientation": "landscape"
            }).encode()
            return self._send(200, manifest, "application/manifest+json")

        if path == "/config.js":
            cfg = f'window.VRM_CONFIG = {{ site: "{SITE}" }};'
            return self._send(200, cfg.encode(), "application/javascript")

        if path in ("/offline", "/offline.html"):
            html = (HERE.parent / "MaintOverview.html").read_bytes()
            return self._send(200, html, "text/html; charset=utf-8")

        if path == "/SS_app.jpg":
            img = HERE.parent / "SS_app.jpg"
            if img.exists():
                return self._send(200, img.read_bytes(), "image/jpeg")
            return self._send(404, b"not found", "text/plain")

        if path == "/assets/custom-gauge-panel.png":
            img = HERE.parent / "assets" / "custom-gauge-panel.png"
            if img.exists():
                return self._send(200, img.read_bytes(), "image/png")
            return self._send(404, b"not found", "text/plain")

        if path == "/assets/echarts.min.js":
            f = HERE.parent / "assets" / "echarts.min.js"
            if f.exists():
                return self._send(200, f.read_bytes(), "application/javascript")
            return self._send(404, b"not found", "text/plain")

        if path == "/assets/mqtt.min.js":
            f = HERE.parent / "assets" / "mqtt.min.js"
            if f.exists():
                return self._send(200, f.read_bytes(), "application/javascript")
            return self._send(404, b"not found", "text/plain")

        if path == "/sw.js":
            f = HERE.parent / "assets" / "sw.js"
            if f.exists():
                return self._send(200, f.read_bytes(), "application/javascript")
            return self._send(404, b"not found", "text/plain")

        if path == "/assets/chart.umd.js":
            f = HERE.parent / "assets" / "chart.umd.js"
            if f.exists():
                return self._send(200, f.read_bytes(), "application/javascript")
            return self._send(404, b"not found", "text/plain")

        if path.startswith("/docs/"):
            fname = Path(path[len("/docs/"):]).name  # strip any directory traversal
            f = HERE.parent / "docs" / fname
            if f.exists() and f.suffix.lower() == ".pdf":
                return self._send(200, f.read_bytes(), "application/pdf")
            return self._send(404, b"not found", "text/plain")

        if path == "/api/live":
            with _live_lock:
                data = dict(_live_cache)
            body = json.dumps({"ok": True, "connected": _live_connected, "data": data}).encode()
            return self._send(200, body, "application/json")

        if path == "/api/shore-limit":
            lims = {k: v["limit"] for k, v in shore_limits().items()}
            return self._send(200, json.dumps(lims).encode(), "application/json")

        if path == "/api/version":
            repo = Path.home() / "OA423-repo"
            try:
                rev = subprocess.run(["git", "-C", str(repo), "rev-parse", "--short", "HEAD"],
                                     capture_output=True, text=True, timeout=5).stdout.strip()
            except Exception:
                rev = ""
            body = json.dumps({"ok": True, "rev": rev, "started": STATE["started"]}).encode()
            return self._send(200, body, "application/json")

        if path == "/api/update":
            # One-tap update from the dashboard: run ~/run.sh fully detached (new session),
            # so it survives run.sh killing this server to restart it with new code.
            runsh = Path.home() / "run.sh"
            if not runsh.exists():
                return self._send(404, b'{"ok":false,"error":"run.sh not found (tablet only)"}', "application/json")
            log = open(Path.home() / "update.log", "a")
            log.write(f"\n[{time.ctime()}] update requested from dashboard\n"); log.flush()
            subprocess.Popen(["bash", str(runsh)], stdout=log, stderr=log, stdin=subprocess.DEVNULL,
                             cwd=str(Path.home()), start_new_session=True)
            return self._send(200, b'{"ok":true}', "application/json")

        if path == "/api/restart-server":
            self._send(200, b'{"ok":true}', "application/json")
            threading.Thread(target=lambda: (time.sleep(1), os._exit(0)), daemon=True).start()
            return

        if path == "/api/restart-camera":
            try:
                subprocess.run(["pkill", "-f", "go2rtc"], check=False)
                time.sleep(1)
                go2rtc = str(Path.home() / "go2rtc")
                cfg    = str(Path.home() / "go2rtc.yaml")
                log    = str(Path.home() / "go2rtc.log")
                with open(log, "a") as lf:
                    subprocess.Popen(["setsid", go2rtc, "-config", cfg],
                                     stdout=lf, stderr=lf,
                                     stdin=subprocess.DEVNULL,
                                     start_new_session=True)
                return self._send(200, b'{"ok":true}', "application/json")
            except Exception as e:
                return self._send(500, json.dumps({"ok": False, "error": str(e)}).encode(), "application/json")

        if path.startswith("/api/"):
            name = path[len("/api/"):]
            if name not in ALLOWED:
                return self._send(404, b'{"error":"unknown endpoint"}', "application/json")
            # Pass through query string (e.g. stats type/interval/start/end), add count for diagnostics.
            query = parsed.query
            if name == "diagnostics" and "count=" not in query:
                query = (query + "&" if query else "") + "count=1000"
            status, body = vrm_get(ALLOWED[name], query)
            return self._send(status, body, "application/json")

        self._send(404, b"not found", "text/plain")


    def do_POST(self):
        path = urlparse(self.path).path
        writers = {"/api/shore-limit": shore_limit_write, "/api/orion": orion_write}
        if path not in writers:
            return self._send(404, b"not found", "text/plain")
        try:
            n = min(int(self.headers.get("Content-Length") or 0), 4096)
        except ValueError:
            n = 0
        status, reply = writers[path](self.rfile.read(n) if n else b"")
        return self._send(status, json.dumps(reply).encode(), "application/json")


def watchdog(server):
    """Stop the server shortly after the browser tab stops sending heartbeats."""
    while True:
        time.sleep(2)
        now = time.time()
        if STATE["beat_seen"]:
            if now - STATE["last_beat"] > IDLE_TIMEOUT:
                print("\npage closed - shutting down.")
                break
        elif now - STATE["started"] > STARTUP_GRACE:
            print("\nno page connected - shutting down.")
            break
    threading.Thread(target=server.shutdown, daemon=True).start()


def main():
    if not TOKEN:
        print("ERROR: VRM_TOKEN is not set.\n"
              "  Create one in VRM -> Preferences -> Integrations -> Access tokens,\n"
              '  then:  export VRM_TOKEN="your-token"  and re-run.', file=sys.stderr)
        sys.exit(1)
    _mqtt_bridge_start()
    server = QuietServer(("0.0.0.0", PORT), Handler)
    url = f"http://localhost:{server.server_address[1]}/"
    try:
        URL_FILE.write_text(url)
    except OSError:
        pass
    print(f"VRM dashboard for installation {SITE}")
    print(f"  -> open  {url}")
    if AUTOSTOP:
        print("  (auto-stops a few seconds after the browser tab is closed)")
        threading.Thread(target=watchdog, args=(server,), daemon=True).start()
    else:
        print("  (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped.")
    finally:
        try:
            URL_FILE.unlink()
        except OSError:
            pass


if __name__ == "__main__":
    main()
