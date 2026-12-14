# CPU cores used per process group over a window, from /proc (no extra dependencies)
import json, os, time, collections
def read():
    out = {}
    for p in filter(str.isdigit, os.listdir("/proc")):
        try:
            stat = open(f"/proc/{p}/stat").read(); cmd = open(f"/proc/{p}/cmdline", "rb").read().replace(b"\0", b" ").decode(errors="replace")
        except OSError: continue
        f = stat.rsplit(")", 1)[1].split(); ticks = int(f[11]) + int(f[12])
        g = "browser" if "--headless" in cmd or "playwright_chromiumdev" in cmd else "publishers" if ("rtsp://127.0.0.1:8554" in cmd and "ffmpeg" in cmd) or "clock.py" in cmd else "backend_demo" if ("uvicorn app.main" in cmd and "8001" in cmd) else "backend_other" if "uvicorn app.main" in cmd else "mediamtx" if cmd.startswith("/mediamtx") else "other"
        out[p] = (g, ticks)
    return out
a = read(); time.sleep(10); b = read(); c = collections.Counter()
for p, (g, t) in b.items():
    if p in a: c[g] += t - a[p][1]
print(json.dumps({k: round(v / os.sysconf("SC_CLK_TCK") / 10, 2) for k, v in c.items()}))
