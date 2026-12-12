// One grid tile = one player = one track of the tab's single RTCPeerConnection (webrtc/session.ts).
// Flow (docs/gstreamer_multicamera_webrtc_architecture.md §5.1):
//   WS /ws --session--> session_id (one per tab)
//   tile  --POST /api/stream/{camera_id} {session_id, fps}--> BE adds a track, sends a new offer
//   client <--offer/ice-- WS, client --answer/ice--> WS   (handled once, in session.ts)
//   FPS change: PATCH /api/stream/{camera_id} (no SDP renegotiation)
//   tile closed: DELETE /api/stream/{camera_id}; the peer connection stays for the other tiles
import { subscribeStream, unsubscribeStream, updateStream } from '../api/stream'
import type { ClientStats, TrackStatePayload } from '../types'
import { streamSession } from './session'

export type PlayerState = 'idle' | 'negotiating' | 'playing' | 'failed'

export interface PlayerCallbacks {
  onStream: (s: MediaStream | null) => void
  onState: (s: PlayerState, err?: string) => void
  onStats: (s: ClientStats) => void
}

export interface Player {
  start(): void
  setFps(fps: number): void
  stop(): void
}

export function createPlayer(cameraId: string, fps: number, cb: PlayerCallbacks): Player {
  return new WebRtcPlayer(cameraId, fps, cb)
}

const NEGOTIATE_TIMEOUT_MS = 10_000

class WebRtcPlayer implements Player {
  private session = streamSession()
  /** Track of this tile in the current session; null until the POST succeeds. */
  private track: { sessionId: string; subscriptionId: string } | null = null
  private detach: (() => void) | null = null
  private offReset: (() => void) | null = null
  // REST calls of one tile run in order: a DELETE must not overtake the POST it undoes (React
  // mounts, unmounts and remounts effects quickly), and an FPS change must target the live track.
  private ops: Promise<unknown> = Promise.resolve()
  private statsTimer: number | undefined
  private negTimer: number | undefined
  private retryTimer: number | undefined
  private lastBytes = 0
  private lastTs = 0
  private playing = false
  private stopped = false

  constructor(private cameraId: string, private fps: number, private cb: PlayerCallbacks) {}

  start() {
    this.stopped = false
    // The session died with the WS: its tracks are gone on the BE too, so only local state is dropped.
    this.offReset = this.session.onReset(() => {
      this.dropLocal()
      if (!this.stopped) this.open()
    })
    this.open()
  }

  private enqueue<T>(op: () => Promise<T>): Promise<T> {
    const run = this.ops.then(op, op)
    this.ops = run.catch(() => undefined)
    return run
  }

  private open() {
    this.cb.onState('negotiating')
    clearTimeout(this.negTimer)
    this.negTimer = window.setTimeout(() => this.fail('negotiation timeout'), NEGOTIATE_TIMEOUT_MS)
    this.enqueue(async () => {
      const sessionId = await this.session.sessionReady()
      if (this.stopped || this.track) return
      const t = await subscribeStream(this.cameraId, { session_id: sessionId, fps: this.fps })
      if (this.stopped) {
        // stop() ran while the POST was in flight, when there was no track to remove yet.
        await unsubscribeStream(this.cameraId, sessionId)
        return
      }
      this.track = { sessionId, subscriptionId: t.subscription_id }
      this.detach = this.session.attach(t.subscription_id, {
        onTrack: (track) => this.cb.onStream(new MediaStream([track])),
        onState: (s) => this.onTrackState(s),
      })
    }).catch((e) => this.fail(String(e?.message ?? e)))
  }

  private onTrackState(s: TrackStatePayload) {
    if (s.state === 'ACTIVE' && !this.playing) {
      this.playing = true
      clearTimeout(this.negTimer)
      this.cb.onState('playing')
      this.startStats()
    } else if (s.state === 'FAILED' || s.state === 'CLOSED') {
      this.fail(s.message ?? `track ${s.state.toLowerCase()}`)
    }
  }

  setFps(fps: number) {
    if (fps === this.fps) return
    this.fps = fps
    this.enqueue(async () => {
      if (this.track) await updateStream(this.cameraId, { session_id: this.track.sessionId, fps })
    }).catch((e) => console.warn('[webrtc] fps change failed', e))
  }

  /** Client-side measurements for this tile's receiver only: received FPS, latency, RTT, bitrate. */
  private startStats() {
    clearInterval(this.statsTimer)
    this.statsTimer = window.setInterval(async () => {
      const receiver = this.track ? this.session.receiverOf(this.track.subscriptionId) : null
      if (!receiver) return
      const report = await receiver.getStats()
      const out: ClientStats = { fps: null, latency_ms: null, rtt_ms: null, bitrate_kbps: null, width: null, height: null }
      report.forEach((r) => {
        if (r.type === 'inbound-rtp' && r.kind === 'video') {
          out.fps = r.framesPerSecond ?? null
          out.width = r.frameWidth ?? null
          out.height = r.frameHeight ?? null
          if (r.jitterBufferEmittedCount) out.latency_ms = (r.jitterBufferDelay / r.jitterBufferEmittedCount) * 1000
          if (this.lastTs) out.bitrate_kbps = ((r.bytesReceived - this.lastBytes) * 8) / (r.timestamp - this.lastTs)
          this.lastBytes = r.bytesReceived
          this.lastTs = r.timestamp
        }
        if (r.type === 'candidate-pair' && r.nominated && r.currentRoundTripTime != null) {
          out.rtt_ms = r.currentRoundTripTime * 1000
        }
      })
      this.cb.onStats(out)
    }, 1000)
  }

  private fail(err: string) {
    if (this.stopped) return
    this.cb.onState('failed', err)
    clearTimeout(this.retryTimer)
    this.retryTimer = window.setTimeout(() => this.retry(), 3000)
  }

  /** Remove this tile's track (if any) and add it again; the other tiles are not touched. */
  private retry() {
    if (this.stopped) return
    this.removeTrack()
    this.open()
  }

  private removeTrack() {
    const t = this.track
    this.dropLocal()
    if (t && t.sessionId === this.session.currentSessionId) {
      this.enqueue(() => unsubscribeStream(this.cameraId, t.sessionId)).catch(() => undefined)
    }
  }

  private dropLocal() {
    clearInterval(this.statsTimer)
    clearTimeout(this.negTimer)
    clearTimeout(this.retryTimer)
    this.detach?.()
    this.detach = null
    this.track = null
    this.playing = false
    this.lastBytes = this.lastTs = 0
    this.cb.onStream(null)
  }

  stop() {
    this.stopped = true
    this.offReset?.()
    this.removeTrack()
    this.cb.onState('idle')
  }
}
