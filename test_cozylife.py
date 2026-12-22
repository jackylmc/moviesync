import json
import socket
import time
from pathlib import Path

cfg = json.loads(Path(__file__).with_name("config.local.json").read_text(encoding="utf-8"))
cozy = cfg["cozylife"]

s = socket.create_connection((cozy["ip"], int(cozy.get("port", 5555))), timeout=3)
s.settimeout(2)


def send_hsv(h, sat=1000, bri=1000):
    msg = {
        "cmd": 3,
        "pv": 0,
        "sn": str(int(time.time() * 1000)),
        "msg": {"attr": [2, 3, 4, 5, 6], "data": {"2": 0, "3": 65535, "4": bri, "5": h, "6": sat}},
    }
    s.sendall((json.dumps(msg) + "\r\n").encode("ascii"))
    try:
        print(f"Hue {h}:", s.recv(1024).decode("ascii", "ignore").strip())
    except socket.timeout:
        print(f"Hue {h}: timeout (no reply)")


for name, hue in [("RED", 0), ("GREEN", 120), ("YELLOW", 60)]:
    print("->", name)
    send_hsv(hue)
    time.sleep(2)

s.close()
