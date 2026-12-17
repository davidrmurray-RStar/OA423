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


# ── Off-shore draw history (hours-remaining estimate on the SOC gauge) ──────
# A period starts when shore power is removed and ends when it comes back.
# While off shore, battery current (system/0/Dc/Battery/Current, negative =
# discharging) is integrated every DRAW_SAMPLE_S seconds. Average net draw =
# Ah used / hours elapsed; hours left = remaining Ah / average draw.
# Remaining Ah comes from the shunt's capacity if the Cerbo publishes it,
# else from BATT_CAPACITY_AH, else it is learned from Ah used vs SOC drop.
# State is saved to DRAW_FILE so a server restart or tablet reboot does not
# lose the period in progress.
DRAW_FILE = HERE / ".draw_history.json"
DRAW_SAMPLE_S = 10
DRAW_SHORE_DEBOUNCE_S = 30   # shore must stay changed this long (transfer switch blips)
DRAW_MIN_S = 10 * 60         # need 10 min of data before showing an estimate
DRAW_MAX_GAP_S = 120         # longer gaps (server down) are not integrated
DRAW_LEARN_SOC = 3.0         # learn capacity once SOC has dropped this many %
BATT_CAPACITY_AH = float(os.environ.get("BATT_CAPACITY_AH", "560") or 0)  # fallback if no banks are defined

# 24 V house banks, in parallel behind one shunt. The SOC gauge has a toggle per bank; the
# hours-left estimate uses the combined Ah of the banks switched on. The selection is saved
# in BANKS_FILE so the tablet keeps it across restarts. SOC % itself is not rescaled: banks
# in parallel sit at the same voltage and so at about the same SOC, so only the Ah behind
# that % changes when a bank is taken off line.
BATT_BANKS = [
    {"id": "b1", "name": "Bank 1", "ah": 280},
    {"id": "b2", "name": "Bank 2", "ah": 280},
    {"id": "b3", "name": "Bank 3", "ah": 200},
]
BANKS_FILE = HERE / ".battery_banks.json"
_banks_lock = threading.Lock()
_banks_on = {b["id"] for b in BATT_BANKS}      # all on until the user changes it


def _banks_load():
    global _banks_on
    try:
        on = json.loads(BANKS_FILE.read_text()).get("online")
        if isinstance(on, list):
            _banks_on = {b["id"] for b in BATT_BANKS if b["id"] in on}
    except (OSError, ValueError, AttributeError):
        pass


def banks_status():
    with _banks_lock:
        on = set(_banks_on)
    return {"banks": [dict(b, on=b["id"] in on) for b in BATT_BANKS],
            "total_ah": sum(b["ah"] for b in BATT_BANKS if b["id"] in on)}


def banks_write(body: bytes):
    """POST /api/banks {"online": ["b1", "b3"]} → saves the selection, returns banks_status()."""
    global _banks_on
    try:
        on = json.loads(body or b"{}").get("online")
        if not isinstance(on, list):
            raise ValueError
    except (ValueError, AttributeError):
        return 400, {"ok": False, "error": "expected {\"online\": [bank ids]}"}
    with _banks_lock:
        _banks_on = {b["id"] for b in BATT_BANKS if b["id"] in on}
        try:
            tmp = BANKS_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps({"online": sorted(_banks_on)}))
            tmp.replace(BANKS_FILE)
        except OSError as e:
            print(f"banks: could not save selection: {e}", file=sys.stderr)
    return 200, dict(banks_status(), ok=True)

_draw_lock = threading.Lock()
_draw = {"shore": None, "pend": None, "pend_since": 0, "cur": None, "last": None}


def _num(v):
    try:
        v = float(v)
        return v if v == v else None
    except (TypeError, ValueError):
        return None


def _shore_now(cache):
    """True/False when shore power state is known from any MultiPlus, else None."""
    seen = None
    for k, v in cache.items():
        p = k.split("/")
        if p[0] != "vebus" or len(p) < 4:
            continue
        rest = "/".join(p[2:])
        if rest == "Ac/ActiveIn/Connected" and _num(v) is not None:
            if _num(v) == 1:
                return True
            seen = False
        elif rest == "Ac/ActiveIn/L1/V" and _num(v) is not None and seen is None:
            if _num(v) > 90:
                return True
            seen = False
    return seen


def _capacity_ah(cache, soc):
    """(remaining Ah, source) from the Cerbo, or (None, None)."""
    for k, v in cache.items():
        if k.startswith("battery/") and k.endswith("/Capacity") and _num(v):
            return _num(v), "shunt"
    for k, v in cache.items():
        if k.startswith("battery/") and k.endswith("/InstalledCapacity") and _num(v) and soc is not None:
            return _num(v) * soc / 100, "shunt"
    return None, None


def _draw_save():
    try:
        tmp = DRAW_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps({"cur": _draw["cur"], "last": _draw["last"]}))
        tmp.replace(DRAW_FILE)
    except OSError:
        pass


def _draw_load():
    try:
        d = json.loads(DRAW_FILE.read_text())
        _draw["cur"], _draw["last"] = d.get("cur"), d.get("last")
    except (OSError, ValueError):
        pass


def _draw_tick(now):
    with _live_lock:
        cache = dict(_live_cache)
    shore = _shore_now(cache) if _live_connected else None
    amps = _num(cache.get("system/0/Dc/Battery/Current"))
    soc = _num(cache.get("system/0/Dc/Battery/Soc"))
    with _draw_lock:
        d = _draw
        if shore is not None:
            if d["shore"] is None:
                d["shore"] = shore
                if shore and d["cur"]:          # came back on shore while we were down
                    d["last"], d["cur"] = d["cur"], None
                elif not shore and not d["cur"]:  # already off shore at start-up
                    d["cur"] = {"start": now, "t": now, "secs": 0.0, "ah": 0.0,
                                "soc0": soc, "soc": soc, "partial": True}
            elif shore != d["shore"]:
                if d["pend"] != shore:
                    d["pend"], d["pend_since"] = shore, now
                elif now - d["pend_since"] >= DRAW_SHORE_DEBOUNCE_S:
                    d["shore"], d["pend"] = shore, None
                    if shore:                    # shore reapplied: close the period
                        if d["cur"]:
                            d["cur"]["end"] = now
                            d["last"], d["cur"] = d["cur"], None
                    else:                        # shore removed: start a new period
                        d["cur"] = {"start": d["pend_since"], "t": now, "secs": 0.0, "ah": 0.0,
                                    "soc0": soc, "soc": soc}
                    _draw_save()
            else:
                d["pend"] = None
        c = d["cur"]
        if c and d["shore"] is False:
            dt = now - c["t"]
            if amps is not None and 0 < dt <= DRAW_MAX_GAP_S:
                c["secs"] += dt
                c["ah"] += -amps * dt / 3600     # Ah taken out (net of solar/alternator)
            c["t"] = now
            if soc is not None:
                if c.get("soc0") is None:
                    c["soc0"] = soc
                c["soc"] = soc
            if int(now) % 60 < DRAW_SAMPLE_S:
                _draw_save()


def draw_status():
    """Summary for the SOC gauge overlay, sent with /api/live."""
    with _live_lock:
        cache = dict(_live_cache)
    soc = _num(cache.get("system/0/Dc/Battery/Soc"))
    with _draw_lock:
        d = _draw
        on_shore = d["shore"]
        per = d["cur"] if on_shore is False else d["last"]
        per = dict(per) if per else None
    out = {"shore": on_shore, "period": None}
    if not per:
        return out
    secs = per.get("secs") or 0
    avg = per["ah"] / (secs / 3600) if secs > 0 else None
    if BATT_BANKS:                                # banks switched on at the SOC gauge
        cap = banks_status()["total_ah"]
        rem, src = (cap * soc / 100, "banks") if soc is not None else (None, None)
        if cap <= 0:
            rem, src = 0.0, "banks"
    else:
        rem, src = _capacity_ah(cache, soc)
        if rem is None and soc is not None and BATT_CAPACITY_AH > 0:
            rem, src = BATT_CAPACITY_AH * soc / 100, "setting"
    drop = (per.get("soc0") or 0) - (per.get("soc") or 0)
    if rem is None and not BATT_BANKS and soc is not None and drop >= DRAW_LEARN_SOC and per["ah"] > 0:
        rem, src = per["ah"] / drop * soc, "learned"
    hours = rem / avg if (rem is not None and avg and avg > 0.2) else None
    out["period"] = {
        "active": on_shore is False, "start": per.get("start"), "end": per.get("end"),
        "secs": round(secs), "ah": round(per["ah"], 2),
        "avg_a": round(avg, 2) if avg is not None else None,
        "ready": secs >= DRAW_MIN_S, "partial": bool(per.get("partial")),
        "hours": round(hours, 1) if hours is not None else None, "cap_src": src,
        "rem_ah": round(rem) if rem is not None else None,
    }
    return out


def _draw_start():
    _banks_load()
    _draw_load()

    def loop():
        while True:
            try:
                _draw_tick(time.time())
            except Exception as e:
                print(f"draw tracker: {e}", file=sys.stderr)
            time.sleep(DRAW_SAMPLE_S)

    threading.Thread(target=loop, daemon=True).start()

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
            body = json.dumps({"ok": True, "connected": _live_connected, "data": data,
                               "draw": draw_status(), "banks": banks_status()}).encode()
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
            # Restart in place: re-exec this same process (same pid, same command line), so the
            # server comes back even when run.sh's restart loop is no longer running. Exiting
            # and relying on the loop left the dashboard dead whenever Android had killed the loop.
            self._send(200, b'{"ok":true}', "application/json")
            threading.Thread(target=_restart_self, daemon=True).start()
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
        writers = {"/api/shore-limit": shore_limit_write, "/api/orion": orion_write,
                   "/api/banks": banks_write}
        if path not in writers:
            return self._send(404, b"not found", "text/plain")
        try:
            n = min(int(self.headers.get("Content-Length") or 0), 4096)
        except ValueError:
            n = 0
        status, reply = writers[path](self.rfile.read(n) if n else b"")
        return self._send(status, json.dumps(reply).encode(), "application/json")


# Page watchdog (tablet only). The dashboard page sends /heartbeat every 3 s. If Chrome's
# tab crashes ("Aw, Snap!"), the page's own self-heal code is dead too, so nothing reloads
# it. When heartbeats have been missing for PAGE_DEAD_S, re-open the dashboard with
# Android's `am start`; the application_id extra makes Chrome reuse the same tab rather
# than piling up new ones. Backs off (10, 20, 40, 60 min) until heartbeats come back, so a
# screen that is simply off, or the user in another app, isn't disturbed over and over.
PAGE_DEAD_S = float(os.environ.get("VRM_PAGE_DEAD_S", "600"))
PAGE_APP_ID = "oa423"


def page_open_cmd(url):
    return ["am", "start", "-a", "android.intent.action.VIEW", "-d", url,
            "-e", "com.android.browser.application_id", PAGE_APP_ID]


def _page_watchdog_start():
    import shutil
    if AUTOSTOP or PAGE_DEAD_S <= 0 or not shutil.which("am"):
        return                                    # not on the tablet (or disabled)

    def loop():
        tries, last_try = 0, 0.0
        while True:
            time.sleep(15)
            now = time.time()
            since = STATE["last_beat"] if STATE["beat_seen"] else STATE["started"]
            if STATE["beat_seen"] and now - STATE["last_beat"] < 30:
                tries = 0                         # page is alive
                continue
            wait = min(PAGE_DEAD_S * (2 ** tries), 3600)
            if now - since < PAGE_DEAD_S or now - last_try < wait:
                continue
            url = f"http://localhost:{PORT}/?tab=live"
            print(f"[{time.ctime()}] no heartbeat from the dashboard page for "
                  f"{int(now - since)} s - re-opening it", file=sys.stderr)
            try:
                subprocess.run(page_open_cmd(url), capture_output=True, timeout=20)
            except Exception as e:
                print(f"page watchdog: {e}", file=sys.stderr)
            tries, last_try = tries + 1, now

    threading.Thread(target=loop, daemon=True).start()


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


def _restart_self():
    time.sleep(1)                                   # let the reply reach the browser
    try:
        sys.stdout.flush(); sys.stderr.flush()
        argv = list(getattr(sys, "orig_argv", None) or [sys.executable] + sys.argv)
        os.execv(sys.executable, argv)              # never returns on success
    except Exception as e:
        print(f"[{time.ctime()}] in-place restart failed ({e}), exiting for run.sh loop", file=sys.stderr)
        os._exit(0)


def main():
    if not TOKEN:
        print("ERROR: VRM_TOKEN is not set.\n"
              "  Create one in VRM -> Preferences -> Integrations -> Access tokens,\n"
              '  then:  export VRM_TOKEN="your-token"  and re-run.', file=sys.stderr)
        sys.exit(1)
    _mqtt_bridge_start()
    _draw_start()
    _page_watchdog_start()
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
