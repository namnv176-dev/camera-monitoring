import subprocess, time
W, H, FPS = 1280, 720, 30
ff = subprocess.Popen(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-",
    "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency", "-g", "30", "-bf", "0", "-f", "rtsp", "-rtsp_transport", "tcp", "rtsp://127.0.0.1:8554/clock"], stdin=subprocess.PIPE)
body = bytes([90]) * (W * (H - 64)); chroma = bytes([128]) * (W * H // 2)
due = time.monotonic()
while True:
    ms = int(time.time() * 1000)
    bits = [1, 0, 1, 0] + [(ms >> (41 - i)) & 1 for i in range(42)] + [0, 1, 0, 1]
    row = b"".join(bytes([235 if b else 16]) * 25 for b in bits).ljust(W, b"\x10")
    ff.stdin.write(row * 64 + body + chroma); ff.stdin.flush()
    due += 1 / FPS
    time.sleep(max(0, due - time.monotonic()))
