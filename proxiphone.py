#!/usr/bin/env python3
"""
ProxiPhone — Ambient Edition
The room speaks through vibration.
Ambient sensing feeds ProxiPhone.
No one types. The space sends the message.
"""

import json, time, threading, webbrowser
from http.server import HTTPServer, BaseHTTPRequestHandler
from datetime import datetime
from urllib.parse import urlparse, parse_qs
from urllib.request import urlopen
from urllib.error import URLError

import socket as _socket
PORT      = 8767
SERVER_IP = (lambda: (s := _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM),
             s.connect(("8.8.8.8", 80)), s.getsockname()[0], s.close())[2])()
del _socket
ESP32_URL = "http://localhost:8770/data"

PHONE_TIMEOUT        = 10.0
ACTIVE_DURATION      = 4.0
ROOM_TIMEOUT         = 60.0
CONFIRM_CYCLES       = 3
CONFIDENCE_THRESHOLD = 0.75
LOG_MAX              = 30
MSG_MAX_CHARS        = 50

AMBIENT_COOLDOWN     = 10.0
AMBIENT_POLL_S       = 2.0
ESP32_HISTORY        = 10
AMBIENT_LOG_MAX      = 5

# rooms[code] = {
#   phones:      { id -> {seen, last_ping_ms} }
#   pairs:       { frozenset -> {kalman, streak, active, detections, active_until, connected_at, confidence} }
#   log:         [str]
#   last_active: float
#   messages:    [{text, from_id, ts, read_by, fetched_at?}]
# }
rooms = {}
lock  = threading.Lock()

# ambient state — global, not per-room (ESP32 sees the physical space, not a room code)
ambient = {
    "esp32_online":   False,
    "esp32_readings": [],     # last ESP32_HISTORY entries [{count, ts}]
    "last_events":    [],     # last AMBIENT_LOG_MAX ambient events [{event, ts}]
    "cooldowns":      {},     # event_name -> last_fired float
    "room_state":     "EMPTY",
}
ambient_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Kalman filter
# ---------------------------------------------------------------------------

def make_kalman():
    return {"P": 1.0, "x": 0.0}

def kalman_update(k, z):
    Q, R  = 0.01, 1.0
    k["P"] += Q
    K      = k["P"] / (k["P"] + R)
    k["x"] += K * (z - k["x"])
    k["P"] *= (1 - K)
    return k["x"]

def confidence(smoothed_delta):
    return max(0.0, 1.0 - smoothed_delta / 100.0)


# ---------------------------------------------------------------------------
# Room lifecycle
# ---------------------------------------------------------------------------

def get_room(code):
    if code not in rooms:
        rooms[code] = {
            "phones":      {},
            "pairs":       {},
            "log":         [],
            "last_active": time.time(),
            "messages":    [],
        }
    rooms[code]["last_active"] = time.time()
    return rooms[code]

def purge_stale_rooms():
    now  = time.time()
    dead = [c for c, r in rooms.items() if now - r["last_active"] > ROOM_TIMEOUT]
    for c in dead:
        del rooms[c]


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

def log_event(room, msg):
    ts = datetime.now().strftime("%H:%M:%S.") + f"{datetime.now().microsecond // 1000:03d}"
    room["log"].append(f"{ts}  {msg}")
    if len(room["log"]) > LOG_MAX:
        room["log"].pop(0)


# ---------------------------------------------------------------------------
# Proximity check
# ---------------------------------------------------------------------------

def check_proximity(room):
    now    = time.time()
    phones = {k: v for k, v in room["phones"].items()
              if now - v["seen"] < PHONE_TIMEOUT}
    ids = list(phones.keys())
    if len(ids) < 2:
        return

    for i in range(len(ids)):
        for j in range(i + 1, len(ids)):
            a, b = ids[i], ids[j]
            ta   = phones[a]["last_ping_ms"]
            tb   = phones[b]["last_ping_ms"]
            if ta is None or tb is None:
                continue

            delta    = abs(ta - tb)
            pair_key = frozenset([a, b])

            if pair_key not in room["pairs"]:
                room["pairs"][pair_key] = {
                    "kalman":       make_kalman(),
                    "streak":       0,
                    "active":       False,
                    "detections":   0,
                    "active_until": 0.0,
                    "connected_at": None,
                    "confidence":   0.0,
                }
            pair     = room["pairs"][pair_key]
            smoothed = kalman_update(pair["kalman"], delta)
            conf     = confidence(smoothed)
            pair["confidence"] = conf

            if conf >= CONFIDENCE_THRESHOLD:
                pair["streak"] += 1
                if pair["streak"] >= CONFIRM_CYCLES:
                    if not pair["active"]:
                        pair["active"]       = True
                        pair["detections"]  += 1
                        pair["connected_at"] = now
                        log_event(room, f"proximity: {a[:6]} <-> {b[:6]}  conf={conf:.2f}  delta={delta:.0f}ms")
                    pair["active_until"] = now + ACTIVE_DURATION
            else:
                pair["streak"] = max(0, pair["streak"] - 1)
                if pair["active"] and now > pair["active_until"]:
                    pair["active"]       = False
                    pair["connected_at"] = None


# ---------------------------------------------------------------------------
# Ambient / ESP32 sensing
# ---------------------------------------------------------------------------

def derive_room_state(readings):
    if not readings:
        return "EMPTY"
    count = readings[-1]["count"]
    if count == 0:
        return "EMPTY"
    if count == 1:
        return "QUIET"
    if len(readings) >= 3:
        c1, c2, c3 = readings[-3]["count"], readings[-2]["count"], readings[-1]["count"]
        if c3 > c2 > c1:
            return "ARRIVING"
        if c3 < c2 < c1:
            return "DEPARTING"
    return "OCCUPIED"

def detect_ambient_event(readings):
    if len(readings) < 2:
        return None
    prev_count = readings[-2]["count"]
    curr_count = readings[-1]["count"]
    delta      = curr_count - prev_count

    if delta >= 1:
        if curr_count == 1 and prev_count == 0:
            return None     # device appeared from zero — not meaningful
        return "ARRIVED"
    if delta <= -1:
        if curr_count == 1:
            return "ALONE"
        if curr_count == 0:
            return "DEPARTED"
        return "DEPARTED"

    # trend check for APPROACHING — rising over last 5
    if len(readings) >= 5:
        counts = [r["count"] for r in readings[-5:]]
        if all(counts[i] <= counts[i+1] for i in range(4)) and counts[-1] > counts[0]:
            return "APPROACHING"

    return None

def ambient_haptic(event):
    patterns = {
        "APPROACHING": [100, 50, 100],
        "ARRIVED":     [100, 50, 100, 50, 200],
        "DEPARTED":    [300],
        "ALONE":       [500],
    }
    return patterns.get(event, [])

def ambient_tones(event):
    tones = {
        "APPROACHING": [440, 660],
        "ARRIVED":     [440, 660, 880],
        "DEPARTED":    [880, 440],
        "ALONE":       [220],
    }
    return tones.get(event, [])

def poll_esp32():
    while True:
        try:
            with urlopen(ESP32_URL, timeout=2) as resp:
                raw = json.loads(resp.read().decode())
            # expect list of node objects or single object; find people_counter node
            nodes = raw if isinstance(raw, list) else [raw]
            node  = None
            for n in nodes:
                if isinstance(n, dict) and n.get("id") == "people_counter":
                    node = n
                    break
            if node is None and nodes:
                node = nodes[0]
            count = int(node.get("device_count", node.get("count", node.get("temperature", 0)))) if node else 0
            now   = time.time()
            with ambient_lock:
                ambient["esp32_online"] = True
                ambient["esp32_readings"].append({"count": count, "ts": now})
                if len(ambient["esp32_readings"]) > ESP32_HISTORY:
                    ambient["esp32_readings"].pop(0)
                readings = ambient["esp32_readings"]
                ambient["room_state"] = derive_room_state(readings)
                event = detect_ambient_event(readings)
                if event:
                    last_fired = ambient["cooldowns"].get(event, 0)
                    if now - last_fired >= AMBIENT_COOLDOWN:
                        ambient["cooldowns"][event] = now
                        ambient["last_events"].append({
                            "event": event,
                            "ts":    now,
                            "count": count,
                        })
                        if len(ambient["last_events"]) > AMBIENT_LOG_MAX:
                            ambient["last_events"].pop(0)
        except (URLError, OSError, ValueError, KeyError):
            with ambient_lock:
                ambient["esp32_online"] = False
        time.sleep(AMBIENT_POLL_S)


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def do_GET(self):
        parsed = urlparse(self.path)
        path   = parsed.path
        params = parse_qs(parsed.query)
        pid    = params.get("id",    [None])[0]
        code   = params.get("room",  [None])[0]
        after  = params.get("after", [None])[0]

        if path == "/ping":
            if not pid or not code:
                self._json({"ok": False}); return
            t    = time.time()
            t_ms = t * 1000
            with lock:
                purge_stale_rooms()
                room = get_room(code)
                if pid not in room["phones"]:
                    room["phones"][pid] = {"seen": t, "last_ping_ms": None}
                    log_event(room, f"phone online: {pid[:6]}")
                room["phones"][pid]["seen"]         = t
                room["phones"][pid]["last_ping_ms"] = t_ms
                check_proximity(room)
            self._json({"ok": True, "t": t_ms})

        elif path == "/status":
            if not pid or not code:
                self._json({"error": "missing params"}); return
            now = time.time()
            with lock:
                if code not in rooms:
                    self._json({
                        "phones": 0, "near": False, "confidence": 0.0,
                        "detections": 0, "connected_at": None, "log": [],
                    }); return
                room = get_room(code)
                active_phones = {k: v for k, v in room["phones"].items()
                                 if now - v["seen"] < PHONE_TIMEOUT}
                near, best_conf, conn_at, total_det = False, 0.0, None, 0
                for pair in room["pairs"].values():
                    total_det += pair["detections"]
                    if pair["active"] and now <= pair["active_until"]:
                        near = True
                        if pair["confidence"] > best_conf:
                            best_conf = pair["confidence"]
                            conn_at   = pair["connected_at"]
                out = {
                    "phones":       len(active_phones),
                    "near":         near,
                    "confidence":   round(best_conf, 3),
                    "detections":   total_det,
                    "connected_at": conn_at,
                    "log":          room["log"][-8:],
                }
            self._json(out)

        elif path == "/message":
            if not code or not pid:
                self._json({"message": None}); return
            after_ts = float(after) if after else 0.0
            now = time.time()
            with lock:
                if code not in rooms:
                    self._json({"message": None}); return
                room = get_room(code)
                room["messages"] = [m for m in room.get("messages", [])
                                    if now - m["ts"] < 60 and not (m.get("fetched_at") and now - m["fetched_at"] > 1.0)]
                found = None
                for m in reversed(room.get("messages", [])):
                    if (m["from_id"] != pid and m["ts"] > after_ts
                            and pid not in m["read_by"]
                            and now - m["ts"] >= 0
                            and (not m.get("fetched_at") or now - m["fetched_at"] < 1.0)):
                        m["read_by"].add(pid)
                        if not m.get("fetched_at"):
                            m["fetched_at"] = now
                        found = m
                        break
                out = {"message": {"text": found["text"], "ts": found["ts"]}} if found else {"message": None}
            self._json(out)

        elif path == "/ambient":
            now = time.time()
            with ambient_lock:
                readings   = ambient["esp32_readings"]
                online     = ambient["esp32_online"]
                state      = ambient["room_state"]
                count      = readings[-1]["count"] if readings else 0
                trend      = derive_room_state(readings)
                last_ev    = ambient["last_events"][-1] if ambient["last_events"] else None
                log_out    = []
                for ev in ambient["last_events"]:
                    ago = int(now - ev["ts"])
                    log_out.append({
                        "event": ev["event"],
                        "ts":    ev["ts"],
                        "ago":   ago,
                        "count": ev["count"],
                    })
                pending_event = None
                # check if a new event fired that the client hasn't received yet
                # clients poll /ambient and apply haptics/tones on their side
                if last_ev:
                    pending_event = {
                        "event":   last_ev["event"],
                        "ts":      last_ev["ts"],
                        "haptic":  ambient_haptic(last_ev["event"]),
                        "tones":   ambient_tones(last_ev["event"]),
                    }
            self._json({
                "online":        online,
                "state":         state,
                "count":         count,
                "trend":         trend,
                "last_event":    pending_event,
                "log":           log_out,
            })

        else:
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(HTML.encode())

    def do_POST(self):
        parsed = urlparse(self.path)
        path   = parsed.path
        params = parse_qs(parsed.query)
        code   = params.get("room", [None])[0]

        if path == "/message":
            if not code:
                self._json({"ok": False}); return
            length = int(self.headers.get("Content-Length", 0))
            body   = self.rfile.read(length)
            try:
                data = json.loads(body)
            except Exception:
                self._json({"ok": False}); return
            text    = str(data.get("text", ""))[:MSG_MAX_CHARS]
            from_id = str(data.get("from", ""))
            with lock:
                purge_stale_rooms()
                room = get_room(code)
                if "messages" not in room:
                    room["messages"] = []
                room["messages"].append({"text": text, "from_id": from_id,
                                         "ts": time.time(), "read_by": set()})
                log_event(room, f"message from {from_id[:6]}: {repr(text)}")
            self._json({"ok": True})
        else:
            self.send_response(404)
            self.end_headers()

    def _json(self, data):
        body = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)


# ---------------------------------------------------------------------------
# HTML / CSS / JS
# ---------------------------------------------------------------------------

HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, user-scalable=no">
<title>ProxiPhone</title>
<link href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@300;400;700&display=swap" rel="stylesheet">
<style>
*, *::before, *::after { margin:0; padding:0; box-sizing:border-box; }
:root {
  --bg:    #070709;
  --bor:   #1a1a20;
  --cyan:  #00e5ff;
  --green: #00e676;
  --mute:  #55556a;
  --text:  #d8d8e0;
}
html, body { width:100%; height:100%; }
body {
  background: var(--bg);
  color: var(--text);
  font-family: 'JetBrains Mono', monospace;
  height: 100vh;
  display: flex;
  align-items: center;
  justify-content: center;
  overflow: hidden;
}

.screen {
  position: absolute;
  inset: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  padding: 40px 32px;
  opacity: 0;
  pointer-events: none;
  transition: opacity 0.5s ease;
}
.screen.visible { opacity:1; pointer-events:all; }

/* ---- screen-room ---- */
#screen-room { gap: 48px; }

.wordmark {
  font-size: 9px;
  letter-spacing: .4em;
  color: var(--mute);
}
.room-hint {
  font-size: 11px;
  letter-spacing: .2em;
  color: var(--mute);
  text-align: center;
  line-height: 2;
}
#room-input {
  width: 180px;
  background: transparent;
  border: none;
  border-bottom: 1px solid var(--bor);
  color: var(--text);
  font-family: 'JetBrains Mono', monospace;
  font-size: 48px;
  font-weight: 700;
  letter-spacing: .22em;
  text-align: center;
  padding: 8px 0 12px;
  outline: none;
  transition: border-color .3s;
  -webkit-appearance: none;
}
#room-input:focus { border-bottom-color: var(--cyan); }
#room-input::placeholder { color: var(--bor); }
#room-btn {
  background: transparent;
  border: none;
  color: var(--mute);
  font-family: 'JetBrains Mono', monospace;
  font-size: 9px;
  letter-spacing: .4em;
  padding: 12px 0;
  cursor: pointer;
  transition: color .2s;
}
#room-btn:hover { color: var(--cyan); }

/* ---- screen-signal ---- */
.top-bar {
  width: 100%;
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 8px;
}
.top-room {
  font-size: 9px;
  letter-spacing: .28em;
  color: var(--mute);
}
.top-room b { color: var(--cyan); font-weight: 400; }
.top-status {
  font-size: 9px;
  letter-spacing: .22em;
  color: var(--mute);
  transition: color .4s;
}
.top-status.ready { color: var(--green); }

/* room state pill — sits below top bar */
.room-state-bar {
  width: 100%;
  display: flex;
  justify-content: flex-end;
  margin-bottom: 16px;
}
#room-state-label {
  font-size: 7px;
  letter-spacing: .4em;
  color: var(--mute);
  transition: color .6s;
}
#room-state-label.arriving  { color: var(--cyan); }
#room-state-label.departing { color: var(--mute); }
#room-state-label.occupied  { color: var(--green); }
#room-state-label.quiet     { color: var(--mute); }

/* ---- screen-signal ---- */
#screen-signal {
  justify-content: space-between;
  padding: 44px 32px 32px;
  gap: 0;
}

/* top — receive zone */
.rx-zone {
  flex: 1;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  width: 100%;
  gap: 28px;
  padding-bottom: 16px;
}

.rx-idle {
  width: 48px;
  height: 1px;
  background: var(--bor);
  animation: hum 2.4s ease-in-out infinite;
}
@keyframes hum {
  0%,100% { opacity:.2; transform:scaleX(1);   }
  50%      { opacity:.7; transform:scaleX(1.4); }
}

.rx-eq {
  display: none;
  align-items: flex-end;
  gap: 4px;
  height: 36px;
}
.eq-bar {
  width: 3px;
  border-radius: 2px;
  background: var(--cyan);
  transition: height .05s ease;
}

.rx-revealed {
  display: none;
  font-size: 22px;
  font-weight: 700;
  letter-spacing: .08em;
  text-align: center;
  line-height: 1.4;
}

.rx-hint {
  font-size: 8px;
  letter-spacing: .24em;
  color: var(--mute);
  min-height: 14px;
  text-align: center;
}

/* proximity dot */
.signal-dot {
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: var(--bor);
  transition: background .6s ease, box-shadow .6s ease;
  align-self: center;
}
.signal-dot.near {
  background: var(--green);
  box-shadow: 0 0 10px rgba(0,230,118,0.5);
}

/* divider */
.divider {
  width: 100%;
  height: 1px;
  background: var(--bor);
  margin: 0 0 20px;
}

/* bottom — compose zone */
.tx-zone {
  width: 100%;
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.tx-top {
  display: flex;
  align-items: flex-end;
  gap: 0;
}

#send-text {
  flex: 1;
  background: transparent;
  border: none;
  border-bottom: 1px solid var(--bor);
  color: var(--text);
  font-family: 'JetBrains Mono', monospace;
  font-size: 16px;
  font-weight: 400;
  line-height: 1.5;
  resize: none;
  outline: none;
  padding: 0 0 10px;
  height: 52px;
  transition: border-color .25s;
  -webkit-appearance: none;
}
#send-text:focus { border-bottom-color: var(--cyan); }
#send-text::placeholder {
  color: var(--bor);
  font-size: 13px;
  letter-spacing: .06em;
}

.tx-bottom {
  display: flex;
  justify-content: space-between;
  align-items: center;
}
#char-count {
  font-size: 8px;
  letter-spacing: .18em;
  color: var(--bor);
  transition: color .2s;
}
#char-count.filling { color: var(--mute); }
#char-count.warn    { color: var(--cyan); }

#send-btn {
  background: transparent;
  border: none;
  color: var(--mute);
  font-family: 'JetBrains Mono', monospace;
  font-size: 9px;
  letter-spacing: .36em;
  padding: 8px 0;
  cursor: pointer;
  transition: color .2s;
}
#send-btn.ready { color: var(--cyan); }
#send-btn:disabled { color: var(--bor); cursor: default; }

#send-status {
  font-size: 8px;
  letter-spacing: .22em;
  color: var(--mute);
  min-height: 12px;
  text-align: right;
}

/* ---- ambient panel ---- */
.ambient-zone {
  width: 100%;
  border-top: 1px solid var(--bor);
  padding-top: 14px;
  margin-top: 8px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.ambient-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
}

.ambient-label {
  font-size: 7px;
  letter-spacing: .42em;
  color: var(--mute);
}

.ambient-node-dot {
  width: 4px;
  height: 4px;
  border-radius: 50%;
  background: var(--bor);
  transition: background .6s, box-shadow .6s;
}
.ambient-node-dot.online {
  background: var(--green);
  box-shadow: 0 0 6px rgba(0,230,118,0.4);
}

.ambient-body {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 8px;
}

.ambient-count {
  font-size: 8px;
  letter-spacing: .22em;
  color: var(--mute);
  white-space: nowrap;
}
.ambient-count b { color: var(--text); font-weight: 400; }

.ambient-last {
  font-size: 8px;
  letter-spacing: .14em;
  color: var(--mute);
  text-align: right;
  flex: 1;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.ambient-log {
  display: flex;
  flex-direction: column;
  gap: 3px;
}

.ambient-log-line {
  font-size: 7px;
  letter-spacing: .14em;
  color: var(--mute);
  opacity: 0.7;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.ambient-offline {
  font-size: 8px;
  letter-spacing: .3em;
  color: var(--mute);
}

/* particles */
#particles {
  position: fixed;
  inset: 0;
  pointer-events: none;
  z-index: 0;
}
.screen > * { position: relative; z-index: 1; }
</style>
</head>
<body>

<canvas id="particles"></canvas>

<!-- screen 1: enter room -->
<div class="screen visible" id="screen-room">
  <div class="wordmark">PROXIPHONE</div>
  <div class="room-hint">a room for two.<br>same code, same space.</div>
  <input id="room-input" type="tel" maxlength="4" placeholder="0000"
         inputmode="numeric" autocomplete="off">
  <button id="room-btn">enter</button>
</div>

<!-- screen 2: main — receive top, compose, ambient bottom -->
<div class="screen" id="screen-signal">

  <div class="top-bar">
    <span class="top-room">room <b id="top-code">----</b></span>
    <span class="top-status" id="top-status">waiting...</span>
  </div>

  <div class="room-state-bar">
    <span id="room-state-label">--</span>
  </div>

  <div class="rx-zone">
    <div class="rx-idle" id="rx-idle"></div>
    <div class="rx-eq" id="rx-eq">
      <div class="eq-bar"></div><div class="eq-bar"></div>
      <div class="eq-bar"></div><div class="eq-bar"></div>
      <div class="eq-bar"></div><div class="eq-bar"></div>
      <div class="eq-bar"></div><div class="eq-bar"></div>
      <div class="eq-bar"></div>
    </div>
    <div class="rx-revealed" id="rx-revealed"></div>
    <div class="rx-hint" id="rx-hint"></div>
  </div>

  <div class="signal-dot" id="signal-dot"></div>

  <div class="divider"></div>

  <div class="tx-zone">
    <div class="tx-top">
      <textarea id="send-text" maxlength="50"
                placeholder="type something small"
                spellcheck="false" rows="2"></textarea>
    </div>
    <div class="tx-bottom">
      <span id="char-count">0/12</span>
      <button id="send-btn">send</button>
    </div>
    <div id="send-status"></div>
  </div>

  <!-- ambient panel -->
  <div class="ambient-zone" id="ambient-zone">
    <div class="ambient-header">
      <span class="ambient-label">AMBIENT / ROOM INTELLIGENCE</span>
      <div class="ambient-node-dot" id="ambient-node-dot"></div>
    </div>
    <div id="ambient-online-body">
      <div class="ambient-body">
        <span class="ambient-count">devices <b id="ambient-count">--</b></span>
        <span class="ambient-last" id="ambient-last">--</span>
      </div>
      <div class="ambient-log" id="ambient-log"></div>
    </div>
    <div class="ambient-offline" id="ambient-offline" style="display:none">node offline</div>
  </div>

  <div id="debug-strip" style="
    position:absolute; bottom:6px; left:0; right:0;
    padding:0 16px;
    font-size:7px; line-height:1.6;
    color:var(--mute);
    word-break:break-all;
    pointer-events:none;
  "></div>

</div>

<script>
const PING_MS      = 200;
const STATUS_MS    = 350;
const MSG_POLL     = 300;
const AMBIENT_POLL = 2000;
const MAX_CHARS    = 50;

// note frequencies — A through Z, then 0-9
const NOTE_MAP = (() => {
  const m = {};
  'ABCDEFGHIJKLMNOPQRSTUVWXYZ'.split('').forEach((c,i) => {
    m[c] = [220,247,261,294,329,349,392,415,440,466,
            494,523,554,587,622,659,698,740,784,830,
            880,932,988,1047,1109,1175][i];
  });
  for (let i=0;i<=9;i++) m[String(i)] = 110 + i*(196-110)/9;
  m[' '] = null;
  return m;
})();

const TONE_DUR  = 0.065;
const FADE_IN   = 0.006;
const HOLD      = 0.040;
const FADE_OUT  = 0.019;
const GAP       = 0.028;
const SPACE_DUR = 0.180;

let myId = localStorage.getItem('proxiId');
if (!myId) { myId = Math.random().toString(36).slice(2,10); localStorage.setItem('proxiId',myId); }

let myRoom          = null;
let inRoom          = false;
let lastPhones      = 0;
let lastNear        = false;
let tonePlayed      = false;
let audioCtx        = null;
let lastMsgTs       = 0;
let rxBusy          = false;
let lastAmbientEvTs = 0;

function show(id) {
  document.querySelectorAll('.screen').forEach(s => s.classList.remove('visible'));
  document.getElementById(id).classList.add('visible');
}

const roomInput = document.getElementById('room-input');
roomInput.addEventListener('input', () => {
  roomInput.value = roomInput.value.replace(/\D/g,'').slice(0,4);
});
roomInput.addEventListener('keydown', e => { if(e.key==='Enter') joinRoom(); });
document.getElementById('room-btn').addEventListener('click', joinRoom);

function joinRoom() {
  const code = roomInput.value.trim();
  if (code.length !== 4) { roomInput.focus(); return; }
  myRoom = code;
  document.getElementById('top-code').textContent = code;
  const ctx = getCtx();
  if (ctx.state === 'suspended') ctx.resume();
  show('screen-signal');
  pingLoop();
  statusLoop();
  msgPollLoop();
  ambientLoop();
}

function getCtx() {
  if (!audioCtx) audioCtx = new (window.AudioContext||window.webkitAudioContext)();
  return audioCtx;
}

function playConnectionTone() {
  const ctx = getCtx(), t = ctx.currentTime;
  [440,880].forEach((f,i) => {
    const osc=ctx.createOscillator(), g=ctx.createGain();
    osc.connect(g); g.connect(ctx.destination);
    osc.type='sine'; osc.frequency.value=f;
    const s=t+i*0.09, e=s+0.08;
    g.gain.setValueAtTime(0,s);
    g.gain.linearRampToValueAtTime(0.3,s+0.01);
    g.gain.linearRampToValueAtTime(0.3,e-0.01);
    g.gain.linearRampToValueAtTime(0,e);
    osc.start(s); osc.stop(e);
  });
}

function buildTimeline(ctx, text) {
  const chars = text.toUpperCase().split('');
  let cur = ctx.currentTime + 0.06;
  const tl = [];
  chars.forEach(ch => {
    const freq = NOTE_MAP[ch];
    if (freq === undefined) { tl.push({s:cur,d:GAP,f:null});       cur += GAP; }
    else if (freq === null)  { tl.push({s:cur,d:SPACE_DUR,f:null}); cur += SPACE_DUR; }
    else                     { tl.push({s:cur,d:TONE_DUR,f:freq});  cur += TONE_DUR + GAP; }
  });
  return { tl, end: cur };
}

async function playMelody(text) {
  const ctx = getCtx();
  if (ctx.state === 'suspended') await ctx.resume();
  const { tl, end } = buildTimeline(ctx, text);
  tl.forEach(ev => {
    if (!ev.f) return;
    const osc=ctx.createOscillator(), g=ctx.createGain();
    osc.connect(g); g.connect(ctx.destination);
    osc.type='sine'; osc.frequency.value=ev.f;
    g.gain.setValueAtTime(0,ev.s);
    g.gain.linearRampToValueAtTime(0.4,ev.s+FADE_IN);
    g.gain.linearRampToValueAtTime(0.4,ev.s+FADE_IN+HOLD);
    g.gain.linearRampToValueAtTime(0,ev.s+ev.d);
    osc.start(ev.s); osc.stop(ev.s+ev.d+0.01);
  });
  const vib = [];
  text.toUpperCase().split('').forEach(ch => {
    if (ch===' ') vib.push(0,400);
    else if (NOTE_MAP[ch]!==undefined) vib.push(120,60);
  });
  if (navigator.vibrate) navigator.vibrate(vib);
  animateEQ(tl, ctx);
  return new Promise(r => setTimeout(r, Math.ceil((end - ctx.currentTime)*1000)+80));
}

// ambient tones — half gain, soft whisper
function playAmbientTones(freqs) {
  if (!freqs || freqs.length === 0) return;
  const ctx = getCtx();
  if (ctx.state === 'suspended') { ctx.resume(); }
  let t = ctx.currentTime + 0.04;
  freqs.forEach((f, i) => {
    const osc = ctx.createOscillator(), g = ctx.createGain();
    osc.connect(g); g.connect(ctx.destination);
    osc.type = 'sine'; osc.frequency.value = f;
    const dur  = 0.12;
    const step = 0.14;
    const s    = t + i * step;
    g.gain.setValueAtTime(0, s);
    g.gain.linearRampToValueAtTime(0.2, s + 0.015);
    g.gain.linearRampToValueAtTime(0.2, s + dur - 0.02);
    g.gain.linearRampToValueAtTime(0, s + dur);
    osc.start(s); osc.stop(s + dur + 0.01);
  });
}

function animateEQ(tl, ctx) {
  const bars = document.querySelectorAll('.eq-bar');
  let ti = 0;
  function frame() {
    const now = ctx.currentTime;
    while (ti < tl.length-1 && tl[ti].s+tl[ti].d < now) ti++;
    const ev = tl[ti];
    const on = ev.f && now>=ev.s && now<ev.s+ev.d;
    bars.forEach(b => {
      b.style.height = on ? (4+Math.random()*30)+'px' : '3px';
      b.style.opacity = on ? '1' : '0.2';
    });
    if (ti < tl.length-1 || ev.s+ev.d > now) requestAnimationFrame(frame);
    else bars.forEach(b => { b.style.height='3px'; b.style.opacity='0.2'; });
  }
  requestAnimationFrame(frame);
}

function rxIdle() {
  document.getElementById('rx-idle').style.display     = '';
  document.getElementById('rx-eq').style.display       = 'none';
  document.getElementById('rx-revealed').style.display = 'none';
}

async function rxReceive(text) {
  const eqEl  = document.getElementById('rx-eq');
  const revEl = document.getElementById('rx-revealed');

  document.getElementById('rx-idle').style.display = 'none';
  eqEl.style.display  = 'flex';
  revEl.style.display = 'block';
  revEl.innerHTML     = '';

  const ctx = getCtx();
  if (ctx.state === 'suspended') await ctx.resume();

  const { tl, end } = buildTimeline(ctx, text);
  const origin = ctx.currentTime;

  tl.forEach(ev => {
    if (!ev.f) return;
    const osc=ctx.createOscillator(), g=ctx.createGain();
    osc.connect(g); g.connect(ctx.destination);
    osc.type='sine'; osc.frequency.value=ev.f;
    g.gain.setValueAtTime(0,ev.s);
    g.gain.linearRampToValueAtTime(0.4,ev.s+FADE_IN);
    g.gain.linearRampToValueAtTime(0.4,ev.s+FADE_IN+HOLD);
    g.gain.linearRampToValueAtTime(0,ev.s+ev.d);
    osc.start(ev.s); osc.stop(ev.s+ev.d+0.01);
  });

  const vib = [];
  text.toUpperCase().split('').forEach(ch => {
    if (ch===' ') vib.push(0,400);
    else if (NOTE_MAP[ch]!==undefined) vib.push(120,60);
  });
  if (navigator.vibrate) navigator.vibrate(vib);

  const chars = text.split('');
  chars.forEach((ch, i) => {
    const s = document.createElement('span');
    s.textContent = ch === ' ' ? '\u00a0' : ch;
    const t = chars.length > 1 ? i / (chars.length - 1) : 1;
    s.style.color      = `rgb(${Math.round(t*216)},${Math.round(229+t*(216-229))},${Math.round(255+t*(224-255))})`;
    s.style.opacity    = '0';
    s.style.transition = 'opacity 0.06s ease';
    revEl.appendChild(s);
    const delayMs = Math.max(0, (tl[i].s - origin) * 1000);
    setTimeout(() => requestAnimationFrame(() => { s.style.opacity = '1'; }), delayMs);
  });

  animateEQ(tl, ctx);
  await new Promise(r => setTimeout(r, Math.ceil((end - ctx.currentTime)*1000)+80));
  eqEl.style.display = 'none';
}

// compose
const sendText  = document.getElementById('send-text');
const sendBtn   = document.getElementById('send-btn');
const charCount = document.getElementById('char-count');

sendText.addEventListener('input', () => {
  const n = sendText.value.length;
  charCount.textContent = n+'/'+MAX_CHARS;
  charCount.className = n===0?'': n>=40?'warn':'filling';
  sendBtn.className   = n>0?'ready':'';
});

sendBtn.addEventListener('click', async () => {
  const text = sendText.value.trim();
  if (!text || !myRoom) return;
  sendBtn.disabled = true;
  document.getElementById('send-status').textContent = 'sending...';
  try {
    await fetch('/message?room='+myRoom, {
      method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({text, from:myId}),
    });
    document.getElementById('send-status').textContent = 'sent';
    sendText.value=''; charCount.textContent='0/'+MAX_CHARS;
    charCount.className=''; sendBtn.className='';
    setTimeout(()=>{ document.getElementById('send-status').textContent=''; }, 1800);
  } catch(e) {
    document.getElementById('send-status').textContent = 'error';
  }
  sendBtn.disabled = false;
});

// particles
const pCv = document.getElementById('particles');
const pCx = pCv.getContext('2d');
let parts=[], partsOn=false;
function resizeParts(){ pCv.width=innerWidth; pCv.height=innerHeight; }
window.addEventListener('resize', resizeParts); resizeParts();
function spawnParts(){
  const cx=pCv.width/2, cy=pCv.height/2;
  for(let i=0;i<14;i++){
    const a=Math.random()*Math.PI*2, sp=0.4+Math.random()*0.9;
    parts.push({x:cx,y:cy,vx:Math.cos(a)*sp,vy:Math.sin(a)*sp,
                life:1,decay:.007+Math.random()*.007,r:.8+Math.random()*1.6});
  }
}
(function animParts(){
  pCx.clearRect(0,0,pCv.width,pCv.height);
  if(partsOn && Math.random()<.09) spawnParts();
  parts=parts.filter(p=>p.life>0);
  parts.forEach(p=>{
    p.x+=p.vx; p.y+=p.vy; p.life-=p.decay;
    pCx.beginPath(); pCx.arc(p.x,p.y,p.r,0,Math.PI*2);
    pCx.fillStyle=`rgba(0,230,118,${p.life*0.4})`; pCx.fill();
  });
  requestAnimationFrame(animParts);
})();

function fmtAgo(seconds) {
  if (seconds < 60)  return seconds + 's ago';
  if (seconds < 3600) return Math.floor(seconds/60) + 'm ago';
  return Math.floor(seconds/3600) + 'h ago';
}

function updateRoomStateLabel(state) {
  const el = document.getElementById('room-state-label');
  if (!el) return;
  el.textContent = state || '--';
  el.className = '';
  const s = (state||'').toLowerCase();
  if (s === 'arriving')  el.classList.add('arriving');
  else if (s === 'departing') el.classList.add('departing');
  else if (s === 'occupied')  el.classList.add('occupied');
  else if (s === 'quiet')     el.classList.add('quiet');
}

// debug strip
const debugLog = [];
function pushDebug(obj) {
  debugLog.push(JSON.stringify(obj));
  if (debugLog.length > 3) debugLog.shift();
  const el = document.getElementById('debug-strip');
  if (el) el.textContent = debugLog.join('  |  ');
}

// loops
function pingLoop(){
  if(!myRoom) return;
  fetch('/ping?id='+myId+'&room='+myRoom).catch(()=>{});
  setTimeout(pingLoop, PING_MS);
}

function statusLoop(){
  if(!myRoom) return;
  fetch('/status?id='+myId+'&room='+myRoom)
    .then(r=>r.json())
    .then(d=>{
      const phones = d.phones||0;
      const near   = d.near||false;

      if (phones >= 2 && !inRoom) {
        inRoom = true;
        if (!tonePlayed) { playConnectionTone(); tonePlayed=true; }
        if (navigator.vibrate) navigator.vibrate([200,100,200]);
        partsOn = true;
        setTimeout(()=>{ partsOn=false; }, 3000);
      }
      if (phones < 2) { inRoom=false; tonePlayed=false; }

      const st = document.getElementById('top-status');
      if (st) {
        st.textContent = phones >= 2 ? 'connected' : 'waiting...';
        st.classList.toggle('ready', phones >= 2);
      }

      const dot = document.getElementById('signal-dot');
      if (dot) dot.classList.toggle('near', near);

      lastPhones = phones;
      lastNear   = near;
    })
    .catch(()=>{});
  setTimeout(statusLoop, STATUS_MS);
}

function msgPollLoop(){
  if(!myRoom) return;
  if(!rxBusy){
    fetch('/message?room='+myRoom+'&after='+lastMsgTs+'&id='+myId)
      .then(r=>r.json())
      .then(async d=>{
        pushDebug(d);
        if(!d.message || !d.message.text) return;
        lastMsgTs=d.message.ts; rxBusy=true;
        await rxReceive(d.message.text);
        rxBusy=false;
      })
      .catch(()=>{});
  }
  setTimeout(msgPollLoop, MSG_POLL);
}

function ambientLoop(){
  fetch('/ambient')
    .then(r=>r.json())
    .then(d=>{
      const online  = d.online;
      const state   = d.state  || 'EMPTY';
      const count   = d.count  || 0;
      const log     = d.log    || [];
      const lastEv  = d.last_event;

      updateRoomStateLabel(state);

      const nodeDot = document.getElementById('ambient-node-dot');
      const onlineBody = document.getElementById('ambient-online-body');
      const offlineMsg = document.getElementById('ambient-offline');

      if (nodeDot) nodeDot.classList.toggle('online', online);

      if (online) {
        if (onlineBody) onlineBody.style.display = '';
        if (offlineMsg) offlineMsg.style.display = 'none';

        const countEl = document.getElementById('ambient-count');
        if (countEl) countEl.textContent = count;

        const lastEl = document.getElementById('ambient-last');
        if (lastEl && lastEv) {
          lastEl.textContent = lastEv.event + '  ' + fmtAgo(lastEv.ago);
        } else if (lastEl) {
          lastEl.textContent = 'no events yet';
        }

        const logEl = document.getElementById('ambient-log');
        if (logEl) {
          logEl.innerHTML = '';
          const recent = log.slice(-5).reverse();
          recent.forEach(ev => {
            const line = document.createElement('div');
            line.className = 'ambient-log-line';
            const d = new Date(ev.ts * 1000);
            const hms = d.getHours().toString().padStart(2,'0') + ':' +
                        d.getMinutes().toString().padStart(2,'0') + ':' +
                        d.getSeconds().toString().padStart(2,'0');
            line.textContent = hms + '  ' + ev.event + '  devices:' + ev.count;
            logEl.appendChild(line);
          });
        }
      } else {
        if (onlineBody) onlineBody.style.display = 'none';
        if (offlineMsg) offlineMsg.style.display = '';
      }

      // fire ambient haptic + tone if this is a new event
      if (lastEv && lastEv.ts !== lastAmbientEvTs) {
        lastAmbientEvTs = lastEv.ts;
        if (online) {
          if (navigator.vibrate && lastEv.haptic && lastEv.haptic.length) {
            navigator.vibrate(lastEv.haptic);
          }
          if (lastEv.tones && lastEv.tones.length) {
            playAmbientTones(lastEv.tones);
          }
        }
      }
    })
    .catch(()=>{
      updateRoomStateLabel('--');
      const nodeDot = document.getElementById('ambient-node-dot');
      if (nodeDot) nodeDot.classList.remove('online');
      const onlineBody = document.getElementById('ambient-online-body');
      const offlineMsg = document.getElementById('ambient-offline');
      if (onlineBody) onlineBody.style.display = 'none';
      if (offlineMsg) offlineMsg.style.display = '';
    });
  setTimeout(ambientLoop, AMBIENT_POLL);
}
</script>
</body>
</html>"""


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    print("\n  ProxiPhone -- Ambient Edition")
    print("  Proximity detection + haptic melody + room intelligence")
    print(f"\n  Open on both phones:")
    print(f"  http://{SERVER_IP}:{PORT}")
    print("\n  Both phones enter the same 4-digit room code.")
    print("  Type a message on one phone. The other hears it first.")
    print("  The room itself speaks when people arrive or depart.")
    print("\n  Ctrl+C to stop\n")

    esp32_thread = threading.Thread(target=poll_esp32, daemon=True)
    esp32_thread.start()

    webbrowser.open(f"http://localhost:{PORT}")
    try:
        HTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
    except KeyboardInterrupt:
        total = sum(
            sum(p["detections"] for p in r["pairs"].values())
            for r in rooms.values()
        )
        print(f"\n  Done. Total detections: {total}\n")


if __name__ == "__main__":
    main()
