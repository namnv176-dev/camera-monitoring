"""Scripted end-to-end demo against the isolated demo stack (FE :5174, BE :8001).

Records a video of a headless Google Chrome session, takes screenshots at each step, and writes
step timestamps, browser console, WebSocket frames and REST snapshots for the report's evidence.
"""
import json
import os
import signal
import subprocess
import sys
import time
import urllib.request

from playwright.sync_api import sync_playwright

OUT = sys.argv[1]
# The repo root, so the script works from any checkout (report/demo/scripts/ -> repo).
REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
FE = "http://127.0.0.1:5174"
API = "http://127.0.0.1:8001/api"
os.makedirs(f"{OUT}/screenshots", exist_ok=True)
os.makedirs(f"{OUT}/video", exist_ok=True)

CAMS = [  # name, path, resolution ceiling, fps ceiling
    ("Front door", "door", "1920x1080", 30),
    ("Office", "office", "1280x720", 30),
    ("License plate", "lpr", "1920x1080", 30),
    ("Yard (demo publisher)", "yard", "1920x1080", 30),
]


def now():
    t = time.time()
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + f".{int(t * 1000) % 1000:03d}Z"


steps = open(f"{OUT}/steps.log", "w")


def step(msg):
    line = f"{now()} {msg}"
    steps.write(line + "\n")
    steps.flush()
    print(line, flush=True)


def api(path, method="GET", body=None):
    req = urllib.request.Request(API + path, method=method)
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, data) as r:
        raw = r.read()
        return json.loads(raw) if raw else None


def cam_id(path):
    return next(c["id"] for c in api("/cameras") if c["path"] == path)


def wait_state(path, states, timeout):
    t0 = time.time()
    while time.time() - t0 < timeout:
        st = api(f"/cameras/{cam_id(path)}/status")
        if st["state"] in states:
            return st, time.time() - t0
        time.sleep(0.25)
    raise TimeoutError(f"{path} never reached {states}")


yard = None


def start_yard():
    global yard
    yard = subprocess.Popen(
        ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-re", "-stream_loop", "-1",
         "-fflags", "+genpts", "-i", f"{REPO}/video/garden.mp4", "-c:v", "copy", "-an",
         "-f", "rtsp", "-rtsp_transport", "tcp", "rtsp://127.0.0.1:8554/yard"],
        start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def stop_yard():
    os.killpg(yard.pid, signal.SIGTERM)
    yard.wait(5)


ws_log = open(f"{OUT}/ws-frames.log", "w")
console_log = open(f"{OUT}/browser-console.log", "w")
ws_counts = {}


def log_frame(direction, payload):
    # metrics/stats arrive every second per camera: keep every 10th so the file stays readable.
    try:
        kind = json.loads(payload).get("type", "?")
    except Exception:
        kind = "?"
    n = ws_counts[(direction, kind)] = ws_counts.get((direction, kind), 0) + 1
    if kind in ("metrics", "stats") and n % 10 != 1:
        return
    text = payload if len(payload) <= 600 else payload[:600] + f"... [{len(payload)} bytes]"
    ws_log.write(f"{now()} {direction} {text}\n")
    ws_log.flush()


start_yard()
time.sleep(3)

with sync_playwright() as p:
    browser = p.chromium.launch(channel="chrome", headless=True)
    ctx = browser.new_context(viewport={"width": 1600, "height": 900},
                              record_video_dir=f"{OUT}/video",
                              record_video_size={"width": 1600, "height": 900})
    page = ctx.new_page()
    page.on("console", lambda m: (console_log.write(f"{now()} [{m.type}] {m.text}\n"), console_log.flush()))
    page.on("websocket", lambda ws: (ws.on("framereceived", lambda f: log_frame("<-", f)),
                                     ws.on("framesent", lambda f: log_frame("->", f))))

    def shot(name):
        page.screenshot(path=f"{OUT}/screenshots/{name}.png")
        step(f"screenshot {name}.png")

    step("open Cameras page (empty database)")
    page.goto(FE + "/cameras")
    page.wait_for_timeout(2500)
    shot("01-cameras-empty")

    for i, (name, path, res, fps) in enumerate(CAMS):
        page.get_by_role("button", name="+ Add camera").click()
        page.locator("form input[placeholder='Main gate']").fill(name)
        page.locator("form input[placeholder='main-gate']").fill(path)
        page.locator("form select").select_option(res)
        page.locator("form input[type=number]").fill(str(fps))
        if i == 0:
            shot("02-register-form")
        step(f"register camera path={path} resolution={res} fps={fps} (POST /api/cameras via UI)")
        page.get_by_role("button", name="Create").click()
        page.wait_for_timeout(1200)
    for _, path, _, _ in CAMS:
        st, dt = wait_state(path, {"CONNECTED"}, 20)
        step(f"camera {path} CONNECTED ({dt:.1f}s after polling started)")
    page.wait_for_timeout(1500)
    shot("03-cameras-registered-connected")

    step("open Monitor page, 2x2 grid")
    page.goto(FE + "/monitor")
    page.wait_for_function(
        "() => [...document.querySelectorAll('video')].filter(v => v.readyState >= 2 && v.videoWidth > 0).length >= 4",
        timeout=30000)
    step("all 4 tiles are playing video (readyState>=2)")
    page.wait_for_timeout(6000)
    shot("04-monitor-grid-playing")

    tiles = page.locator(".tile")
    step("tile #2 (office): FPS -> 5 (PATCH /api/stream/{camera_id})")
    tiles.nth(1).locator("select[title='FPS for this tile']").select_option("5")
    page.wait_for_timeout(7000)
    shot("05-monitor-office-5fps")
    step("tile #1 (door): FPS -> 30")
    tiles.nth(0).locator("select[title='FPS for this tile']").select_option("30")
    step("tile #3 (lpr): FPS -> 1")
    tiles.nth(2).locator("select[title='FPS for this tile']").select_option("1")
    page.wait_for_timeout(8000)
    shot("06-monitor-mixed-fps")

    step("FAILURE: stop the yard RTSP publisher")
    stop_yard()
    st, dt = wait_state("yard", {"RECONNECTING", "CONNECTING", "RESTARTING"}, 15)
    step(f"yard -> {st['state']} after {dt:.1f}s (reconnect_count={st['reconnect_count']})")
    page.wait_for_timeout(1500)
    shot("07-monitor-yard-reconnecting")
    st, dt = wait_state("yard", {"DISCONNECTED"}, 60)
    step(f"yard -> DISCONNECTED (Lost) after a further {dt:.1f}s (reconnect_count={st['reconnect_count']})")
    page.wait_for_timeout(1500)
    shot("08-monitor-yard-lost")

    step("RECOVERY: restart the yard RTSP publisher")
    start_yard()
    st, dt = wait_state("yard", {"CONNECTED"}, 60)
    step(f"yard -> CONNECTED after {dt:.1f}s (reconnect_count={st['reconnect_count']})")
    page.wait_for_timeout(5000)
    shot("09-monitor-yard-recovered")

    step("live camera config: Edit office, FPS ceiling 30 -> 10, resolution 1280x720 -> 640x360 (PATCH /api/cameras/{id})")
    page.goto(FE + "/cameras")
    page.wait_for_timeout(1500)
    page.locator("tr", has_text="office").get_by_role("button", name="Edit").click()
    page.locator("form input[type=number]").fill("10")
    page.locator("form select").select_option("640x360")
    shot("10-edit-office-ceiling")
    page.get_by_role("button", name="Save").click()
    page.wait_for_timeout(1500)
    page.goto(FE + "/monitor")
    page.wait_for_timeout(2000)
    step("office tile set to 30 fps; server clamps it to the new 10 fps ceiling")
    page.locator(".tile").nth(1).locator("select[title='FPS for this tile']").select_option("30")
    page.wait_for_timeout(8000)
    shot("11-monitor-office-clamped")

    step("open Events page")
    page.goto(FE + "/events")
    page.wait_for_timeout(2500)
    shot("12-events")

    step("open camera detail for yard")
    page.goto(FE + f"/cameras/{cam_id('yard')}")
    page.wait_for_timeout(3000)
    shot("13-camera-detail-yard")

    page.goto(FE + "/monitor")
    page.wait_for_timeout(4000)
    step("end of recording")
    video_path = page.video.path()
    ctx.close()
    browser.close()

snap = {
    "cameras": api("/cameras"),
    "status": {c["path"]: api(f"/cameras/{c['id']}/status") for c in api("/cameras")},
    "metrics": api("/metrics"),
    "logs": api("/cameras/logs?limit=100"),
}
json.dump(snap, open(f"{OUT}/api-snapshot.json", "w"), indent=2)
json.dump({f"{d} {k}": v for (d, k), v in sorted(ws_counts.items())}, open(f"{OUT}/ws-frame-counts.json", "w"), indent=2)
step(f"video: {video_path}")
stop_yard()
