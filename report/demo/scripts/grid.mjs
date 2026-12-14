// usage: node grid.mjs '<json opts>'
import { chromium } from 'playwright-core'
import { execSync, exec } from 'node:child_process'
const o = { cols: 2, tabs: 1, warm: 20, secs: 60, fps: null, clock: false, ...JSON.parse(process.argv[2] || '{}') }
const browser = await chromium.launch({ executablePath: '/usr/bin/google-chrome', headless: true, args: ['--autoplay-policy=no-user-gesture-required', ...(o.mdns === false ? ['--disable-features=WebRtcHideLocalIpsWithMdns'] : [])] })
const pages = []
for (let t = 0; t < o.tabs; t++) {
  const ctx = await browser.newContext({ viewport: { width: 1600, height: 1000 } })
  await ctx.addInitScript(({ cols, page, fps }) => {
    localStorage.setItem('grid.cols', JSON.stringify(cols))
    localStorage.setItem('grid.page', JSON.stringify(page))
    if (fps) localStorage.setItem('grid.fps', JSON.stringify(Object.fromEntries(Array.from({ length: 64 }, (_, i) => [i, Array.isArray(fps) ? fps[i % fps.length] : fps]))))
    const PC = window.RTCPeerConnection
    window.__pcs = []
    window.RTCPeerConnection = class extends PC { constructor(...a) { super(...a); window.__pcs.push(this) } }
  }, { cols: o.cols, page: t, fps: o.fps })
  const p = await ctx.newPage()
  p.on('console', (m) => m.type() === 'error' && console.error('console:', m.text().slice(0, 200)))
  await p.goto('http://127.0.0.1:5174/')
  pages.push(p)
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms))
const health = async () => { try { return await (await fetch('http://127.0.0.1:8001/api/health', { signal: AbortSignal.timeout(3000) })).json() } catch (e) { return { error: String(e) } } }
const snap = (p) => p.evaluate(async () => {
  const out = []
  for (const pc of window.__pcs.filter((c) => c.connectionState !== 'closed')) {
    const rep = await pc.getStats()
    let rtt = null
    rep.forEach((r) => { if (r.type === 'candidate-pair' && r.nominated && r.currentRoundTripTime != null) rtt = r.currentRoundTripTime * 1000 })
    rep.forEach((r) => {
      if (r.type === 'inbound-rtp' && r.kind === 'video') out.push({ mid: r.mid, ssrc: r.ssrc, t: r.timestamp, frames: r.framesDecoded || 0, dropped: r.framesDropped || 0, jbd: r.jitterBufferDelay || 0, jbn: r.jitterBufferEmittedCount || 0, proc: r.totalProcessingDelay || 0, bytes: r.bytesReceived, w: r.frameWidth, h: r.frameHeight, freeze: r.freezeCount || 0, rtt })
    })
  }
  return out
})
await sleep(o.warm * 1000)
console.log('health_after_warm', JSON.stringify(await health()))
const first = await Promise.all(pages.map(snap))
const sys = [], be = [], lat = []
const srv = {}
const ws = new WebSocket('ws://127.0.0.1:8001/ws')
ws.onmessage = (e) => { const m = JSON.parse(e.data); if (m.type === 'stats') (srv[m.camera_id] ??= []).push(m.payload) }
const cpuP = new Promise((res) => exec('python3 cpu.py', (e, out) => res(String(out).trim())))
const end = Date.now() + o.secs * 1000
while (Date.now() < end) {
  try { sys.push(await (await fetch('http://127.0.0.1:8001/api/metrics', { signal: AbortSignal.timeout(3000) })).json()) } catch {}
  try { be.push(execSync("docker stats --no-stream --format '{{.CPUPerc}}|{{.MemUsage}}' orbro-demo-be").toString().trim()) } catch {}
  if (o.clock) {
    for (const p of pages) lat.push(...await p.evaluate(async () => {
      // Sample on presented frames so the reading is the moment the frame reached the screen.
      const videos = [...document.querySelectorAll('video')].filter((v) => v.videoWidth)
      const c = document.createElement('canvas'); c.width = 1280; c.height = 64
      const g = c.getContext('2d', { willReadFrequently: true })
      const read = (v) => new Promise((res) => {
        const to = setTimeout(() => res(null), 1000)
        v.requestVideoFrameCallback((now, meta) => {
          clearTimeout(to)
          const shown = performance.timeOrigin + meta.expectedDisplayTime
          g.drawImage(v, 0, 0, v.videoWidth, v.videoHeight * 64 / 720, 0, 0, 1280, 64)
          const px = g.getImageData(0, 32, 1280, 1).data
          const bit = (i) => px[(i * 25 + 12) * 4] > 128 ? 1 : 0
          // Marker pattern 1010 + 42 bits of epoch ms + 0101 rejects frames of other cameras.
          if (![1, 0, 1, 0].every((b, i) => bit(i) === b) || ![0, 1, 0, 1].every((b, i) => bit(46 + i) === b)) return res(null)
          let ms = 0
          for (let i = 0; i < 42; i++) ms = ms * 2 + bit(4 + i)
          res(shown - ms)
        })
      })
      const out = []
      for (let k = 0; k < 10; k++) for (const x of await Promise.all(videos.map(read))) if (x != null && x > 0 && x < 30000) out.push(x)
      return out
    }))
  }
  await sleep(2000)
}
const last = await Promise.all(pages.map(snap))
const tiles = []
last.forEach((l, t) => l.forEach((b) => {
  const a = first[t].find((x) => x.ssrc === b.ssrc)
  if (!a) return
  const dt = (b.t - a.t) / 1000, n = b.jbn - a.jbn, f = b.frames - a.frames
  tiles.push({ tab: t, mid: b.mid, res: `${b.w}x${b.h}`, fps: +(f / dt).toFixed(2), dropped: b.dropped - a.dropped, freezes: b.freeze - a.freeze, jitter_ms: n ? +(1000 * (b.jbd - a.jbd) / n).toFixed(1) : null, recv_to_decoded_ms: f ? +(1000 * (b.proc - a.proc) / f).toFixed(1) : null, rtt_ms: b.rtt, kbps: Math.round((b.bytes - a.bytes) * 8 / dt / 1000) })
}))
const avg = (a) => a.length ? +(a.reduce((x, y) => x + y, 0) / a.length).toFixed(1) : null
const pct = (a, q) => a.length ? Math.round([...a].sort((x, y) => x - y)[Math.min(a.length - 1, Math.floor(q * a.length))]) : null
const num = (s) => parseFloat(s), mib = (s) => { const m = s.split('|')[1].split('/')[0].trim(); return m.endsWith('GiB') ? num(m) * 1024 : num(m) }
console.table(tiles)
console.log('tiles_playing', tiles.filter((t) => t.fps > 0).length)
console.log('system', JSON.stringify({ cpu: avg(sys.map((s) => s.cpu)), gpu: avg(sys.filter((s) => s.gpu != null).map((s) => s.gpu)), mem_used_mb: avg(sys.map((s) => s.mem_used_mb)), mem_pct: avg(sys.map((s) => s.mem)) }))
console.log('backend_container', JSON.stringify({ cpu_pct_of_one_core: avg(be.map(num)), mem_mib_first: be.length ? mib(be[0]) : null, mem_mib_last: be.length ? mib(be.at(-1)) : null }))
if (o.clock) console.log('e2e_latency_ms', JSON.stringify({ samples: lat.length, p50: pct(lat, 0.5), p95: pct(lat, 0.95), min: pct(lat, 0), max: pct(lat, 1) }))
const per = Object.values(srv).map((l) => [avg(l.map((x) => x.ingest_fps)), avg(l.map((x) => x.decode_fps)), Math.max(...l.map((x) => x.ingest_fps))])
if (per.length) console.log('server_fps', JSON.stringify({ cameras: per.length, ingest_min: Math.min(...per.map((p) => p[0])), ingest_max: Math.max(...per.map((p) => p[0])), decode_over_ingest_min: +Math.min(...per.map((p) => p[1] / p[0])).toFixed(3) }))
ws.close()
const states = await (async () => { const cams = await (await fetch('http://127.0.0.1:8001/api/cameras')).json(); const n = {}; for (const c of cams) { const st = await (await fetch(`http://127.0.0.1:8001/api/cameras/${c.id}/status`)).json(); n[st.state] = (n[st.state] || 0) + 1; n.reconnects = (n.reconnects || 0) + st.reconnect_count } return n })()
console.log('camera_states', JSON.stringify(states))
console.log('cores_by_group', await cpuP)
console.log('health_end', JSON.stringify(await health()))
await pages[0].screenshot({ path: `shot_${o.cols}x${o.tabs}.png` })
await browser.close()
for (const s of [2, 8]) { await sleep(s * 1000); console.log("health_after_close", JSON.stringify(await health())) }
