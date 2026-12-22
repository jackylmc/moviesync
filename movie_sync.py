import colorsys
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import random
import socket
import sys
import threading
import time
from pathlib import Path

import mss
import numpy as np
import tinytuya

# --- Screen capture ---
TARGET_FPS = 20               # Screen read speed
SAMPLE_STEP = 16              # Reads every 16th pixel for fast CPU usage
MONITOR_INDEX = 1             # 1 = primary display
CROP_TOP = 0.12               # Ignore top widescreen letterbox
CROP_BOTTOM = 0.12            # Ignore bottom widescreen letterbox

# --- WiFi 5001 overhead zone (full centre wash) ---
OVERHEAD_X0 = 0.00            # Sample full active width
OVERHEAD_X1 = 1.00
OVERHEAD_ALPHA = 0.30         # Smoother colour blending
OVERHEAD_SAT_BOOST = 1.30     # Slightly boosts washed-out movie colours overhead
OVERHEAD_MIN_BRI = 0.05       # Dark-scene floor so overhead stays moody, not harsh
OVERHEAD_MAX_BRI = 0.75       # Cap so white flashes aren't harsh overhead
MIN_CMD_INTERVAL = 0.12       # Max ~8 colour updates/sec (keeps Wi-Fi chip smooth)

# --- CozyLife stand bulb zone (left directional accent) ---
LEFT_WIDTH = 0.25             # Sample only far-left 0–25% x (active crop is already 12–88% y)
LEFT_PEAK_FRAC = 0.18         # Average the top 18% most vivid/bright pixels in the left strip
LEFT_DARK_CUTOFF = 0.08       # Below this sampled brightness, keep the bulb dim/off at 0–40
LEFT_GAMMA = 0.55             # Above cutoff, boost steeply with val ** LEFT_GAMMA
LEFT_MIN_ACTIVE_BRI = 0.45    # Once above cutoff, map from 45% to 100% so light penetrates the cover
LEFT_MAX_BRI = 1.0            # Always allow full 1000/1000 brightness on bright hits
LEFT_SAT_BOOST = 1.85         # Clamp to 1.0; sat > 0.25 is pushed toward 0.85–1.0
LEFT_ALPHA_UP = 0.92          # Near-instant jump upward on flashes/scene cuts
LEFT_ALPHA_DOWN = 0.45        # Clean drop-off without jitter
LEFT_MAX_HZ = 8               # Max ~8 CozyLife updates/sec
LEFT_CUT_MIN_INTERVAL = 0.05  # 50ms safety floor when bypassing the normal interval
LEFT_CUT_HUE_JUMP = 30.0      # Bypass interval on hue jumps larger than 30 degrees
LEFT_CUT_BRI_JUMP = 200.0     # Bypass interval on brightness jumps larger than 200/1000
LEFT_DEBUG = False            # When True, print CozyLife HSV sends (max 2/sec)
COZY_PORT = 5555
COZY_SCAN_TIMEOUT = 0.35      # Per-host TCP timeout while scanning the local /24
COZY_RECV_TIMEOUT = 0.15      # Short drain timeout after each send
COZY_HUE_DELTA = 5.0          # Skip tiny colour changes
COZY_SAT_DELTA = 40.0
COZY_BRI_DELTA = 30.0

# --- Dark-scene sampling ---
NEAR_BLACK_LUMA = 0.07        # Down-weight near-black pixels in the colour average
DARK_SCENE_LUMA = 0.10        # Keep very dark scenes dim instead of muddy grey/brown

# --- Fire / explosion settings ---
FIRE_THRESHOLD = 0.06         # Fraction of flame-coloured pixels needed (0.06 = 6%)
FIRE_HOLD_SEC = 0.30          # Keeps fire flicker smooth between flame pulses

# --- Strict lightning settings (ignores normal movement & cuts) ---
LIGHTNING_HOLD = 0.22         # Seconds at capped white-LED flash
LIGHTNING_COOLDOWN = 0.70     # Minimum seconds between flashes
LIGHTNING_WHITE_TEMP = 750    # 500 = warm+cool LEDs, 750 = crisp storm white, 1000 = icy blue-white
WIDE_AVG_JUMP = 0.14          # Normal scene: whole-frame jump needed (+14%)
WIDE_MIN_LUMA = 0.22          # Normal scene: minimum brightness after jump
DARK_BASE_MAX = 0.14          # Dark storm mode activates when scene avg < 0.14
DARK_AVG_JUMP = 0.065         # Dark storm: smaller whole-frame jump catches night bolts
DARK_P95_JUMP = 0.30          # Dark storm: brightest 5% must jump sharply (+30%)
BOLT_MIN_FRAC_WIDE = 0.10     # At least 10% of frame flashes bright (was 0.8% in v3!)
BOLT_MIN_FRAC_DARK = 0.06     # At least 6% of a dark sky flashes cool/white

COZY_CMD_INTERVAL = 1.0 / LEFT_MAX_HZ
OVERHEAD_MAX_VAL = int(round(OVERHEAD_MAX_BRI * 1000))
OVERHEAD_MIN_VAL = int(round(OVERHEAD_MIN_BRI * 1000))
TUYA_VERSION_FALLBACKS = (3.5, 3.4, 3.3)
TUYA_PROTOCOL = 3.5
CONFIG_PATH = Path(__file__).with_name("config.local.json")
DEVICES_PATH = Path(__file__).with_name("devices.json")


def load_local_config():
    if not CONFIG_PATH.exists():
        raise FileNotFoundError(
            "Missing config.local.json. Copy config.example.json to config.local.json "
            "and fill in your device IDs, IPs, and MAC address."
        )
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def save_local_config(cfg):
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    if DEVICES_PATH.exists():
        devices = json.loads(DEVICES_PATH.read_text(encoding="utf-8"))
        tuya = cfg.get("tuya", {})
        if devices and isinstance(devices, list):
            for key in ("name", "id", "key", "ip", "version"):
                if key in tuya:
                    devices[0][key] = tuya[key]
            DEVICES_PATH.write_text(json.dumps(devices, indent=2) + "\n", encoding="utf-8")


def tuya_config(cfg=None):
    cfg = cfg or load_local_config()
    tuya = dict(cfg["tuya"])
    tuya.setdefault("name", "WiFi 5001")
    tuya.setdefault("version", f"{TUYA_PROTOCOL:.1f}")
    return tuya


def cozylife_config(cfg=None):
    cfg = cfg or load_local_config()
    cozy = dict(cfg["cozylife"])
    cozy.setdefault("port", COZY_PORT)
    return cozy


def lan_prefix(cfg=None):
    cfg = cfg or load_local_config()
    return str(cfg.get("lan_prefix") or "192.168.1")


def hsv_to_hex(h: float, s: float, v: float) -> str:
    hi = max(0, min(360, int(round(h))))
    si = max(0, min(1000, int(round(s))))
    vi = max(10, min(OVERHEAD_MAX_VAL, int(round(v))))
    return f"{hi:04x}{si:04x}{vi:04x}"


def hue_diff(a: float, b: float) -> float:
    return abs(((a - b + 180.0) % 360.0) - 180.0)


def _tuya_versions(configured):
    versions = []
    for ver in (float(configured),) + TUYA_VERSION_FALLBACKS:
        if ver not in versions:
            versions.append(ver)
    return versions


def _save_tuya_fields(local_cfg, **fields):
    local_cfg.setdefault("tuya", {}).update(fields)
    save_local_config(local_cfg)


def _save_tuya_version(local_cfg, version):
    _save_tuya_fields(local_cfg, version=f"{version:.1f}")


def _tuya_status_ok(status) -> bool:
    return isinstance(status, dict) and "dps" in status


def _open_tuya(cfg, ip, version):
    bulb = tinytuya.BulbDevice(cfg["id"], ip, cfg["key"])
    bulb.set_version(float(version))
    bulb.set_socketTimeout(3)
    bulb.set_socketPersistent(True)
    try:
        status = bulb.status()
    except Exception as exc:
        status = {"Error": str(exc), "Err": "901", "Payload": None}
    return bulb, status


def _scan_tuya_ip(dev_id):
    print(f"Scanning TinyTuya for WiFi 5001 id={dev_id}...")
    try:
        found = tinytuya.find_device(dev_id=dev_id)
    except Exception as exc:
        print(f"TinyTuya scan failed: {exc}")
        return None
    if not isinstance(found, dict):
        return None
    ip = found.get("ip")
    version = str(found.get("version") or found.get("ver") or "")
    if not ip:
        print("TinyTuya scan did not find WiFi 5001.")
        return None
    if version and version != "3.5":
        print(f"TinyTuya found WiFi 5001 at {ip} advertising version {version}; connecting with 3.5.")
    else:
        print(f"TinyTuya found WiFi 5001 at {ip}.")
    return ip


def connect_bulb():
    local_cfg = load_local_config()
    cfg = tuya_config(local_cfg)
    last_status = None
    ip = cfg["ip"]
    preferred_ver = float(cfg.get("version") or TUYA_PROTOCOL)

    bulb, status = _open_tuya(cfg, ip, preferred_ver)
    if _tuya_status_ok(status):
        return cfg["name"], bulb, status

    last_status = status
    print(f"WiFi 5001 at {ip} failed: {status}")
    try:
        bulb.close()
    except Exception:
        pass

    scanned_ip = _scan_tuya_ip(cfg["id"])
    if scanned_ip:
        if scanned_ip != ip:
            _save_tuya_fields(local_cfg, ip=scanned_ip)
            print(f"Updated config.local.json IP to {scanned_ip}")
        ip = scanned_ip
        cfg["ip"] = ip
        bulb, status = _open_tuya(cfg, ip, TUYA_PROTOCOL)
        if _tuya_status_ok(status):
            if float(cfg.get("version") or 0) != TUYA_PROTOCOL:
                _save_tuya_version(local_cfg, TUYA_PROTOCOL)
            return cfg["name"], bulb, status
        last_status = status
        print(f"WiFi 5001 at {ip} version {TUYA_PROTOCOL:.1f} failed: {status}")
        try:
            bulb.close()
        except Exception:
            pass

    for ver in _tuya_versions(preferred_ver):
        if ver == preferred_ver or ver == TUYA_PROTOCOL:
            continue
        bulb, status = _open_tuya(cfg, ip, ver)
        if _tuya_status_ok(status):
            if float(cfg.get("version") or 0) != ver:
                _save_tuya_version(local_cfg, ver)
                print(f"Updated config.local.json protocol version to {ver:.1f}")
            return cfg["name"], bulb, status
        last_status = status
        err = status.get("Err") if isinstance(status, dict) else None
        print(f"WiFi 5001 version {ver:.1f} failed: {status}")
        try:
            bulb.close()
        except Exception:
            pass
        time.sleep(0.4 if err == "914" else 0.2)

    return cfg["name"], None, last_status


def set_colour(bulb, state, hsv):
    hx = hsv_to_hex(*hsv)
    if state["mode"] != "colour":
        bulb.set_multiple_values({"20": True, "21": "colour", "24": hx}, nowait=True)
        state["mode"] = "colour"
    else:
        bulb.set_value(24, hx, nowait=True)
    state["last_hsv"] = hsv


def set_lightning_white(bulb, state):
    bulb.set_multiple_values(
        {"20": True, "21": "white", "22": OVERHEAD_MAX_VAL, "23": LIGHTNING_WHITE_TEMP},
        nowait=True,
    )
    state["mode"] = "white"
    state["last_hsv"] = None


def restore_state(bulb, original_dps):
    restore = {}
    if "20" in original_dps:
        restore["20"] = original_dps["20"]
    mode = original_dps.get("21")
    if mode == "white":
        restore["21"] = "white"
        for k in ("22", "23"):
            if k in original_dps:
                restore[k] = original_dps[k]
    elif mode == "colour" and "24" in original_dps:
        restore["21"] = "colour"
        restore["24"] = original_dps["24"]
    if restore:
        bulb.set_multiple_values(restore, nowait=True)
        time.sleep(0.3)


def run_test(bulb, state):
    print("1/4 Ambilight movie color follow (storm blue -> forest green -> teal)...")
    for hsv in [(230, 820, 220), (225, 860, 320), (135, 800, 400), (185, 850, 460)]:
        set_colour(bulb, state, hsv)
        time.sleep(0.9)

    print("2/4 Fire flicker (vivid orange-red, 3.5 seconds)...")
    end = time.time() + 3.5
    while time.time() < end:
        hue = random.randint(8, 25)
        sat = random.randint(900, 1000)
        val = random.randint(420, OVERHEAD_MAX_VAL)
        set_colour(bulb, state, (hue, sat, val))
        time.sleep(random.uniform(0.12, 0.19))

    print("3/4 Dark storm -> capped white lightning -> straight back to storm blue...")
    storm_blue = (232, 850, 150)
    set_colour(bulb, state, storm_blue)
    time.sleep(1.3)
    set_lightning_white(bulb, state)
    time.sleep(LIGHTNING_HOLD)
    set_colour(bulb, state, storm_blue)
    time.sleep(0.9)
    set_lightning_white(bulb, state)
    time.sleep(LIGHTNING_HOLD + 0.04)
    set_colour(bulb, state, storm_blue)
    time.sleep(1.2)
    print("4/4 Restoring original light...")


class CozyLifeBulb:
    """Persistent TCP client. All socket I/O after start() runs on a worker thread."""

    def __init__(self, ip=None, port=None, mac=None):
        cozy = cozylife_config()
        self.ip = ip or cozy["ip"]
        self.port = int(port or cozy.get("port") or COZY_PORT)
        self.mac = mac or cozy["mac"]
        self.sock = None
        self.original_data = None
        self._lock = threading.Lock()
        self._pending_hsv = None
        self._last_sent_hsv = None
        self._last_send_time = 0.0
        self._last_error_time = 0.0
        self._last_debug_time = 0.0
        self._stop = threading.Event()
        self._thread = None
        self._started = False

    def _sn(self) -> str:
        return str(int(time.time() * 1000))

    def _close_socket(self):
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None

    def _connect(self):
        self._close_socket()
        try:
            sock = socket.create_connection((self.ip, self.port), timeout=2.0)
        except OSError:
            found = scan_cozylife_ip(port=self.port, mac=self.mac)
            if not found:
                raise
            if found != self.ip:
                print(f"CozyLife IP changed {self.ip} -> {found}")
            self.ip = found
            sock = socket.create_connection((self.ip, self.port), timeout=2.0)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.sock = sock

    def _drain(self, timeout):
        if self.sock is None:
            return b""
        self.sock.settimeout(timeout)
        chunks = []
        try:
            while True:
                chunk = self.sock.recv(1024)
                if not chunk:
                    raise ConnectionError("CozyLife socket closed")
                chunks.append(chunk)
                if timeout <= COZY_RECV_TIMEOUT:
                    break
                self.sock.settimeout(0.05)
        except socket.timeout:
            pass
        return b"".join(chunks)

    def _send(self, payload, recv_timeout, expect_reply=False):
        raw = (json.dumps(payload) + "\r\n").encode("ascii")
        last_error = None
        for _ in range(2):
            try:
                if self.sock is None:
                    self._connect()
                self.sock.sendall(raw)
                reply = self._drain(recv_timeout)
                if expect_reply and not reply:
                    raise TimeoutError("CozyLife query timed out")
                return reply
            except (OSError, TimeoutError, ConnectionError) as exc:
                last_error = exc
                self._close_socket()
        raise ConnectionError(f"CozyLife send failed: {last_error}")

    def start(self):
        self.ip = resolve_cozylife_ip(self.ip, self.port)
        query = {
            "cmd": 2,
            "pv": 0,
            "sn": self._sn(),
            "msg": {"attr": [1, 2, 3, 4, 5, 6]},
        }
        reply = self._send(query, recv_timeout=2.0, expect_reply=True)
        parsed = json.loads(reply.decode("ascii", "ignore").strip().splitlines()[0])
        data = parsed.get("msg", {}).get("data")
        if not isinstance(data, dict):
            raise RuntimeError(f"Unexpected CozyLife query reply: {parsed}")
        self.original_data = {str(k): v for k, v in data.items()}

        power_on = {
            "cmd": 3,
            "pv": 0,
            "sn": self._sn(),
            "msg": {"attr": [1], "data": {"1": 1}},
        }
        self._send(power_on, recv_timeout=2.0)

        self._stop.clear()
        self._thread = threading.Thread(target=self._worker, name="cozylife-worker", daemon=True)
        self._thread.start()
        self._started = True

    def set_target(self, hsv):
        with self._lock:
            self._pending_hsv = hsv

    def _significant_change(self, prev, new) -> bool:
        if prev is None:
            return True
        return (
            hue_diff(prev[0], new[0]) >= COZY_HUE_DELTA
            or abs(prev[1] - new[1]) >= COZY_SAT_DELTA
            or abs(prev[2] - new[2]) >= COZY_BRI_DELTA
        )

    def _send_hsv(self, hsv):
        hue = int(hsv[0]) % 360
        sat = max(0, min(1000, int(hsv[1])))
        bri = max(0, min(1000, int(hsv[2])))
        payload = {
            "cmd": 3,
            "pv": 0,
            "sn": self._sn(),
            "msg": {
                "attr": [2, 3, 4, 5, 6],
                "data": {"2": 0, "3": 65535, "4": bri, "5": hue, "6": sat},
            },
        }
        self._send(payload, recv_timeout=COZY_RECV_TIMEOUT)
        if LEFT_DEBUG:
            now = time.time()
            if (now - self._last_debug_time) >= 0.5:
                print(f"[CozyLife] H={hue} S={sat} V={bri}")
                self._last_debug_time = now

    def _cut_bypass(self, prev, new) -> bool:
        if prev is None:
            return True
        return (
            hue_diff(prev[0], new[0]) > LEFT_CUT_HUE_JUMP
            or abs(prev[2] - new[2]) > LEFT_CUT_BRI_JUMP
        )

    def _worker(self):
        while not self._stop.is_set():
            hsv = None
            with self._lock:
                hsv = self._pending_hsv
            now = time.time()
            if hsv is not None and self._significant_change(self._last_sent_hsv, hsv):
                elapsed = now - self._last_send_time
                min_interval = (
                    LEFT_CUT_MIN_INTERVAL
                    if self._cut_bypass(self._last_sent_hsv, hsv)
                    else COZY_CMD_INTERVAL
                )
                if elapsed >= min_interval:
                    try:
                        self._send_hsv(hsv)
                        self._last_sent_hsv = hsv
                        self._last_send_time = time.time()
                    except Exception as exc:
                        now_err = time.time()
                        if (now_err - self._last_error_time) >= 2.0:
                            print(f"[CozyLife] send error (WiFi 5001 continues): {exc}")
                            self._last_error_time = now_err
                        self._last_send_time = time.time()
            self._stop.wait(0.02)

    def shutdown_restore(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        if self.original_data:
            try:
                colour = {
                    key: self.original_data[key]
                    for key in ("2", "3", "4", "5", "6")
                    if key in self.original_data
                }
                if colour:
                    restore_colour = {
                        "cmd": 3,
                        "pv": 0,
                        "sn": self._sn(),
                        "msg": {"attr": [int(k) for k in colour.keys()], "data": colour},
                    }
                    self._send(restore_colour, recv_timeout=2.0)
                if "1" in self.original_data:
                    restore_power = {
                        "cmd": 3,
                        "pv": 0,
                        "sn": self._sn(),
                        "msg": {"attr": [1], "data": {"1": int(self.original_data["1"])}},
                    }
                    self._send(restore_power, recv_timeout=2.0)
            except Exception as exc:
                print(f"[CozyLife] restore failed: {exc}")
        self._close_socket()
        self._started = False


def _normalize_mac(mac) -> str:
    return "".join(ch for ch in str(mac).lower() if ch in "0123456789abcdef")


def _tcp_open(ip, port, timeout) -> bool:
    try:
        sock = socket.create_connection((ip, port), timeout=timeout)
        sock.close()
        return True
    except OSError:
        return False


def _cozylife_cmd0(ip, port, timeout):
    sock = socket.create_connection((ip, port), timeout=timeout)
    try:
        sock.settimeout(timeout)
        payload = {
            "cmd": 0,
            "pv": 0,
            "sn": str(int(time.time() * 1000)),
            "msg": {},
        }
        sock.sendall((json.dumps(payload) + "\r\n").encode("ascii"))
        reply = sock.recv(1024).decode("ascii", "ignore").strip()
        if not reply:
            return None
        parsed = json.loads(reply.splitlines()[0])
        return parsed.get("msg") if isinstance(parsed, dict) else None
    finally:
        try:
            sock.close()
        except OSError:
            pass


def scan_cozylife_ip(port=None, mac=None, prefix=None):
    cozy = cozylife_config()
    port = int(port or cozy.get("port") or COZY_PORT)
    mac = mac or cozy["mac"]
    prefix = prefix or lan_prefix()
    target = _normalize_mac(mac)
    print(f"Scanning {prefix}.1-254:{port} for CozyLife mac {target}...")

    def probe(host):
        ip = f"{prefix}.{host}"
        try:
            info = _cozylife_cmd0(ip, port, COZY_SCAN_TIMEOUT)
        except (OSError, TimeoutError, json.JSONDecodeError, ValueError):
            return None
        if not isinstance(info, dict):
            return None
        if _normalize_mac(info.get("mac", "")) == target:
            return ip
        return None

    found_ip = None
    with ThreadPoolExecutor(max_workers=64) as pool:
        futures = [pool.submit(probe, host) for host in range(1, 255)]
        for fut in as_completed(futures):
            ip = fut.result()
            if ip:
                found_ip = ip
                break
    if found_ip:
        print(f"Found CozyLife mac {target} at {found_ip}.")
    else:
        print(f"CozyLife mac {target} not found on {prefix}.1-254.")
    return found_ip


def resolve_cozylife_ip(preferred_ip=None, port=None):
    cozy = cozylife_config()
    preferred_ip = preferred_ip or cozy["ip"]
    port = int(port or cozy.get("port") or COZY_PORT)
    if _tcp_open(preferred_ip, port, 2.0):
        return preferred_ip
    print(f"CozyLife TCP connect to {preferred_ip}:{port} failed; scanning LAN...")
    found = scan_cozylife_ip(port=port, mac=cozy["mac"])
    if not found:
        raise ConnectionError(f"CozyLife bulb mac {cozy['mac']} not found")
    local_cfg = load_local_config()
    if found != preferred_ip:
        local_cfg.setdefault("cozylife", {})["ip"] = found
        save_local_config(local_cfg)
        print(f"Updated config.local.json CozyLife IP to {found}")
    return found


def crop_active(frame_bgra):
    fh = frame_bgra.shape[0]
    y0 = int(fh * CROP_TOP)
    y1 = int(fh * (1.0 - CROP_BOTTOM))
    y0 = max(0, min(fh - 1, y0))
    y1 = max(y0 + 1, min(fh, y1))
    return frame_bgra[y0:y1, :, :]


def slice_x(active, x0_frac, x1_frac):
    fw = active.shape[1]
    x0 = int(fw * x0_frac)
    x1 = int(fw * x1_frac)
    x0 = max(0, min(fw - 1, x0))
    x1 = max(x0 + 1, min(fw, x1))
    return active[:, x0:x1, :]


def analyze_zone(zone_bgra):
    small = zone_bgra[::SAMPLE_STEP, ::SAMPLE_STEP, :3]
    b = small[:, :, 0].astype(np.float32)
    g = small[:, :, 1].astype(np.float32)
    r = small[:, :, 2].astype(np.float32)

    luma = ((0.299 * r) + (0.587 * g) + (0.114 * b)) / 255.0
    avg_luma = float(luma.mean())
    p90_luma = float(np.percentile(luma, 90))
    p95_luma = float(np.percentile(luma, 95))

    rgb_max = np.maximum(np.maximum(r, g), b)
    rgb_min = np.minimum(np.minimum(r, g), b)
    sat = np.where(rgb_max > 1.0, (rgb_max - rgb_min) / np.maximum(rgb_max, 1.0), 0.0)
    visible = np.clip((luma - NEAR_BLACK_LUMA) / 0.18, 0.0, 1.0)
    weights = ((sat ** 1.4) * np.sqrt(np.maximum(luma, 0.01)) + 0.015) * (0.05 + 0.95 * visible)
    w_sum = float(weights.sum())
    if w_sum <= 1e-6:
        w_sum = 1.0
        weights = np.ones_like(luma)
    dom_rgb = np.array([
        float((r * weights).sum() / w_sum),
        float((g * weights).sum() / w_sum),
        float((b * weights).sum() / w_sum),
    ], dtype=np.float32)

    fire_mask = (r > 140) & (r > g * 1.18) & (r > b * 1.85) & ((r - b) > 75)
    fire_ratio = float(fire_mask.mean())
    scene_luma = 0.55 * avg_luma + 0.45 * p90_luma
    return {
        "rgb": dom_rgb,
        "luma": luma,
        "r": r,
        "b": b,
        "avg": avg_luma,
        "p90": p90_luma,
        "p95": p95_luma,
        "fire": fire_ratio,
        "scene": scene_luma,
    }


def rgb_to_light_hsv(rgb, scene_luma, sat_boost, min_bri, max_bri, grayscale_sat):
    h_f, s_f, _ = colorsys.rgb_to_hsv(
        float(np.clip(rgb[0] / 255.0, 0.0, 1.0)),
        float(np.clip(rgb[1] / 255.0, 0.0, 1.0)),
        float(np.clip(rgb[2] / 255.0, 0.0, 1.0)),
    )
    if scene_luma < DARK_SCENE_LUMA and s_f <= 0.08:
        s_f = 0.0
    elif s_f > 0.08:
        s_f = min(1.0, s_f * sat_boost)
    else:
        s_f = grayscale_sat
    brightness_norm = min(1.0, max(0.0, (scene_luma ** 0.95) * 1.25))
    if scene_luma < DARK_SCENE_LUMA:
        brightness_norm *= max(0.12, scene_luma / DARK_SCENE_LUMA)
    bri = min_bri + brightness_norm * (max_bri - min_bri)
    return (h_f * 360.0, s_f * 1000.0, bri * 1000.0)


def rgb_to_overhead_hsv(rgb, scene_luma):
    return rgb_to_light_hsv(
        rgb, scene_luma, OVERHEAD_SAT_BOOST, OVERHEAD_MIN_BRI, OVERHEAD_MAX_BRI, 0.25
    )


def analyze_left_zone(zone_bgra):
    small = zone_bgra[::SAMPLE_STEP, ::SAMPLE_STEP, :3]
    b = small[:, :, 0].astype(np.float32)
    g = small[:, :, 1].astype(np.float32)
    r = small[:, :, 2].astype(np.float32)

    luma = ((0.299 * r) + (0.587 * g) + (0.114 * b)) / 255.0
    rgb_max = np.maximum(np.maximum(r, g), b)
    rgb_min = np.minimum(np.minimum(r, g), b)
    sat = np.where(rgb_max > 1.0, (rgb_max - rgb_min) / np.maximum(rgb_max, 1.0), 0.0)

    # Bright + saturated pixels dominate; bright whites (headlights) still score.
    vivid = np.power(np.maximum(luma, 0.0), 1.15) * (0.28 + 0.72 * sat)
    flat = vivid.reshape(-1)
    if flat.size == 0:
        return {
            "rgb": np.array([0.0, 0.0, 0.0], dtype=np.float32),
            "scene": 0.0,
        }

    peak_cut = float(np.percentile(flat, (1.0 - LEFT_PEAK_FRAC) * 100.0))
    peak = vivid >= peak_cut
    weights = np.where(peak, np.square(vivid) + 1e-4, 0.0)
    w_sum = float(weights.sum())
    if w_sum <= 1e-6:
        weights = np.ones_like(luma)
        w_sum = float(weights.sum())

    rgb = np.array([
        float((r * weights).sum() / w_sum),
        float((g * weights).sum() / w_sum),
        float((b * weights).sum() / w_sum),
    ], dtype=np.float32)
    sampled_bri = float((luma * weights).sum() / w_sum)
    return {"rgb": rgb, "scene": sampled_bri}


def rgb_to_left_hsv(rgb, sampled_bri):
    h_f, s_f, _ = colorsys.rgb_to_hsv(
        float(np.clip(rgb[0] / 255.0, 0.0, 1.0)),
        float(np.clip(rgb[1] / 255.0, 0.0, 1.0)),
        float(np.clip(rgb[2] / 255.0, 0.0, 1.0)),
    )
    s_f = min(1.0, s_f * LEFT_SAT_BOOST)
    if s_f > 0.25:
        t = (s_f - 0.25) / 0.75
        s_f = min(1.0, 0.85 + 0.15 * t)

    sampled_bri = float(np.clip(sampled_bri, 0.0, 1.0))
    if sampled_bri < LEFT_DARK_CUTOFF:
        bri = (sampled_bri / LEFT_DARK_CUTOFF) * 40.0
    else:
        boosted = sampled_bri ** LEFT_GAMMA
        lo = LEFT_DARK_CUTOFF ** LEFT_GAMMA
        t = (boosted - lo) / max(1e-6, 1.0 - lo)
        t = max(0.0, min(1.0, t))
        bri_norm = LEFT_MIN_ACTIVE_BRI + t * (LEFT_MAX_BRI - LEFT_MIN_ACTIVE_BRI)
        bri = bri_norm * 1000.0

    return (int(round(h_f * 360.0)) % 360, int(round(s_f * 1000.0)), int(round(bri)))


def significant_change(prev_hsv, new_hsv):
    if prev_hsv is None:
        return True
    return (
        hue_diff(prev_hsv[0], new_hsv[0]) >= 4.0
        or abs(prev_hsv[1] - new_hsv[1]) >= 35.0
        or abs(prev_hsv[2] - new_hsv[2]) >= 25.0
    )


def push_left_accent(cozy, left_zone, smooth_left_rgb, smooth_left_luma):
    if cozy is None:
        return smooth_left_rgb, smooth_left_luma, None
    alpha = LEFT_ALPHA_UP if left_zone["scene"] >= smooth_left_luma else LEFT_ALPHA_DOWN
    smooth_left_rgb = (1.0 - alpha) * smooth_left_rgb + alpha * left_zone["rgb"]
    smooth_left_luma = (1.0 - alpha) * smooth_left_luma + alpha * left_zone["scene"]
    left_hsv = rgb_to_left_hsv(smooth_left_rgb, smooth_left_luma)
    cozy.set_target(left_hsv)
    return smooth_left_rgb, smooth_left_luma, left_hsv


def main():
    debug = "--debug" in sys.argv
    name, bulb, status = connect_bulb()
    print(f"Connected to {name}...")
    if bulb is None or not isinstance(status, dict) or "dps" not in status:
        print(f"Could not read bulb status: {status}")
        print("Make sure the Tuya Smart / Smart Life app is fully closed on your phone.")
        return

    original_dps = status["dps"]
    bulb_state = {"mode": "", "last_hsv": None}
    cozy = None

    try:
        if "--test" in sys.argv:
            run_test(bulb, bulb_state)
            return

        cozy = CozyLifeBulb()
        try:
            cozy.start()
            print(f"Connected to CozyLife stand bulb at {cozy.ip}:{cozy.port}...")
        except Exception as exc:
            print(f"CozyLife bulb unavailable ({exc}). WiFi 5001 will keep running.")
            cozy.shutdown_restore()
            cozy = None

        print("Movie sync running: overhead WiFi 5001 + left CozyLife accent. Press Ctrl+C to stop.")
        history = deque(maxlen=5)  # ~0.20s lookback at 20 FPS
        active_mode = "movie"
        flash_end_time = 0.0
        last_lightning_time = 0.0
        last_cmd_time = 0.0
        fire_clear_time = 0.0
        last_debug_time = 0.0
        frame_interval = 1.0 / TARGET_FPS

        with mss.MSS() as sct:
            monitor = sct.monitors[MONITOR_INDEX]
            raw = np.asarray(sct.grab(monitor))
            active = crop_active(raw)
            overhead = analyze_zone(slice_x(active, OVERHEAD_X0, OVERHEAD_X1))
            left = analyze_left_zone(slice_x(active, 0.0, LEFT_WIDTH))
            smooth_rgb = overhead["rgb"].copy()
            smooth_luma = overhead["scene"]
            smooth_left_rgb = left["rgb"].copy()
            smooth_left_luma = left["scene"]
            history.append((overhead["luma"], overhead["avg"], overhead["p95"]))
            set_colour(bulb, bulb_state, rgb_to_overhead_hsv(smooth_rgb, smooth_luma))
            left_hsv = None
            if cozy is not None:
                left_hsv = rgb_to_left_hsv(smooth_left_rgb, smooth_left_luma)
                cozy.set_target(left_hsv)

            while True:
                loop_start = time.time()
                raw = np.asarray(sct.grab(monitor))
                active = crop_active(raw)
                overhead = analyze_zone(slice_x(active, OVERHEAD_X0, OVERHEAD_X1))
                left = analyze_left_zone(slice_x(active, 0.0, LEFT_WIDTH))
                now = time.time()

                smooth_rgb = (1.0 - OVERHEAD_ALPHA) * smooth_rgb + OVERHEAD_ALPHA * overhead["rgb"]
                smooth_luma = (1.0 - OVERHEAD_ALPHA) * smooth_luma + OVERHEAD_ALPHA * overhead["scene"]
                movie_hsv = rgb_to_overhead_hsv(smooth_rgb, smooth_luma)
                smooth_left_rgb, smooth_left_luma, left_hsv = push_left_accent(
                    cozy, left, smooth_left_rgb, smooth_left_luma
                )

                luma = overhead["luma"]
                avg_luma = overhead["avg"]
                p95_luma = overhead["p95"]
                fire_ratio = overhead["fire"]
                r = overhead["r"]
                b = overhead["b"]

                ref_luma, ref_avg, ref_p95 = history[0]
                if ref_luma.shape != luma.shape:
                    history.clear()
                    history.append((luma, avg_luma, p95_luma))
                    continue

                d_avg = avg_luma - ref_avg
                d_p95 = p95_luma - ref_p95
                cool_jump_mask = ((luma - ref_luma) > 0.22) & (luma > 0.42) & (b >= r * 0.72)
                bolt_frac = float(cool_jump_mask.mean())
                history.append((luma, avg_luma, p95_luma))

                wide_hit = (
                    d_avg >= WIDE_AVG_JUMP
                    and avg_luma >= WIDE_MIN_LUMA
                    and bolt_frac >= BOLT_MIN_FRAC_WIDE
                    and fire_ratio < 0.18
                )
                dark_bolt_hit = (
                    ref_avg < DARK_BASE_MAX
                    and d_avg >= DARK_AVG_JUMP
                    and d_p95 >= DARK_P95_JUMP
                    and bolt_frac >= BOLT_MIN_FRAC_DARK
                    and fire_ratio < 0.12
                )
                lightning_hit = wide_hit or dark_bolt_hit

                if debug and (now - last_debug_time) >= 0.45:
                    left_txt = (
                        f" L_H={left_hsv[0]} L_S={left_hsv[1]} L_V={left_hsv[2]}"
                        if left_hsv is not None
                        else ""
                    )
                    print(
                        f"[DBG] mode={active_mode} avg={avg_luma:.2f} d_avg={d_avg:+.2f} "
                        f"d_p95={d_p95:+.2f} bolt={bolt_frac:.2f} fire={fire_ratio:.2f} "
                        f"H={int(movie_hsv[0])} S={int(movie_hsv[1])} V={int(movie_hsv[2])}"
                        f"{left_txt}"
                    )
                    last_debug_time = now

                if lightning_hit and (now - last_lightning_time) >= LIGHTNING_COOLDOWN:
                    tag = "WIDE" if wide_hit else "DARK"
                    print(
                        f"[LIGHTNING/{tag}] d_avg={d_avg:.2f} d_p95={d_p95:.2f} bolt={bolt_frac:.2f}"
                    )
                    set_lightning_white(bulb, bulb_state)
                    active_mode = "lightning"
                    last_lightning_time = now
                    flash_end_time = now + LIGHTNING_HOLD
                    last_cmd_time = now
                    history.clear()
                    history.append((luma, avg_luma, p95_luma))
                    time.sleep(max(0.005, frame_interval - (time.time() - loop_start)))
                    continue

                if active_mode == "lightning":
                    if now >= flash_end_time:
                        set_colour(bulb, bulb_state, movie_hsv)
                        active_mode = "movie"
                        last_cmd_time = now
                    else:
                        time.sleep(max(0.005, frame_interval - (time.time() - loop_start)))
                        continue

                if fire_ratio >= FIRE_THRESHOLD:
                    fire_clear_time = now + FIRE_HOLD_SEC
                    if (now - last_cmd_time) >= MIN_CMD_INTERVAL:
                        intensity = min(1.0, (fire_ratio - FIRE_THRESHOLD) / 0.25)
                        base_v = 420 + int(intensity * 480)
                        hue = random.randint(8, 25)
                        sat = random.randint(900, 1000)
                        val = max(OVERHEAD_MIN_VAL, min(OVERHEAD_MAX_VAL, base_v + random.randint(-90, 110)))
                        if active_mode != "fire":
                            print(f"[FIRE] ratio={fire_ratio:.2f}")
                            active_mode = "fire"
                        set_colour(bulb, bulb_state, (hue, sat, val))
                        last_cmd_time = now
                elif active_mode == "fire" and now < fire_clear_time:
                    pass
                else:
                    if active_mode == "fire":
                        active_mode = "movie"
                    if (
                        (now - last_cmd_time) >= MIN_CMD_INTERVAL
                        and significant_change(bulb_state["last_hsv"], movie_hsv)
                    ):
                        set_colour(bulb, bulb_state, movie_hsv)
                        last_cmd_time = now

                elapsed = time.time() - loop_start
                time.sleep(max(0.005, frame_interval - elapsed))

    except KeyboardInterrupt:
        print("\nStopping movie sync...")
    finally:
        if cozy is not None:
            cozy.shutdown_restore()
        restore_state(bulb, original_dps)
        bulb.close()
        print("Lights restored.")


if __name__ == "__main__":
    main()
