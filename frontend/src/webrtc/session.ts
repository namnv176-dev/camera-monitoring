// The tab's single RTCPeerConnection (docs/gstreamer_multicamera_webrtc_architecture.md §1, §5).
//
// One WS connection = one BE session = one webrtcbin <-> this one peer connection. Every grid tile is
// one track (m-line) of it: tiles add/remove their camera over REST (api/stream.ts) and the BE answers
// with a new offer covering all current tracks. The BE is always the offerer, so this side only
// answers, which keeps renegotiation glare-free.
//
// Tracks are matched to tiles by MID from the offer's mid_mapping (subscription_id -> mid), never by
// ontrack order: the BE reuses parked m-lines, and a reused m-line fires no new ontrack.
import { ICE_SERVERS } from '../config'
import { hub } from '../realtime/hub'
import type { ServerMessage, ServerSignal, TrackStatePayload } from '../types'

export interface TrackListener {
  onTrack(track: MediaStreamTrack): void
  onState(state: TrackStatePayload): void
}

type OfferSignal = Extract<ServerSignal, { sdp: unknown }>

class StreamSession {
  private sessionId: string | null = null
  private ready!: Promise<string>
  private resolveReady!: (id: string) => void
  private pc: RTCPeerConnection | null = null
  private midBySub = new Map<string, string>()
  private delivered = new Map<string, MediaStreamTrack>()
  private listeners = new Map<string, TrackListener>()
  // track_state can arrive before the tile's POST resolves and it attaches; keep the latest per track.
  private earlyStates = new Map<string, TrackStatePayload>()
  private resetSubs = new Set<() => void>()
  // Offers and ICE are applied strictly in arrival order: setRemoteDescription is async, and a
  // candidate added before its offer is applied would be rejected.
  private chain: Promise<void> = Promise.resolve()

  constructor() {
    this.newReady()
    hub.subscribe((m) => this.onMessage(m))
    // The BE closes the session with the socket, so a WS drop ends every track.
    hub.onState((s) => {
      if (s !== 'open' && this.sessionId) this.reset()
    })
  }

  /** Id of the current session, once the WS has delivered it. */
  sessionReady(): Promise<string> {
    return this.ready
  }

  get currentSessionId(): string | null {
    return this.sessionId
  }

  /** Called when the session is gone (WS dropped or peer failed): tiles must subscribe again. */
  onReset(fn: () => void): () => void {
    this.resetSubs.add(fn)
    return () => this.resetSubs.delete(fn)
  }

  attach(subscriptionId: string, listener: TrackListener): () => void {
    this.listeners.set(subscriptionId, listener)
    const early = this.earlyStates.get(subscriptionId)
    if (early) {
      this.earlyStates.delete(subscriptionId)
      listener.onState(early)
    }
    this.deliverTracks()
    return () => {
      this.listeners.delete(subscriptionId)
      this.delivered.delete(subscriptionId)
      this.earlyStates.delete(subscriptionId)
    }
  }

  /** The receiver of one tile's track, for per-tile getStats(). */
  receiverOf(subscriptionId: string): RTCRtpReceiver | null {
    const mid = this.midBySub.get(subscriptionId)
    return this.pc?.getTransceivers().find((t) => t.mid === mid)?.receiver ?? null
  }

  private newReady() {
    this.ready = new Promise((resolve) => (this.resolveReady = resolve))
  }

  private onMessage(m: ServerMessage) {
    switch (m.type) {
      case 'session':
        if (this.sessionId && this.sessionId !== m.session_id) this.reset()
        this.sessionId = m.session_id
        this.resolveReady(m.session_id)
        break
      case 'signal': {
        if (m.session_id !== this.sessionId) return
        const p = m.payload
        const sessionId = m.session_id
        this.chain = this.chain
          .then(() => ('sdp' in p ? this.handleOffer(sessionId, p) : this.addIce(p.ice)))
          .catch((e) => console.warn('[webrtc] signaling failed', e))
        break
      }
      case 'track_state': {
        if (m.session_id !== this.sessionId) return
        const l = this.listeners.get(m.payload.subscription_id)
        if (l) l.onState(m.payload)
        else this.earlyStates.set(m.payload.subscription_id, m.payload)
        break
      }
      case 'session_state':
        if (m.session_id === this.sessionId && m.payload.state === 'FAILED') this.restart()
        break
    }
  }

  private peer(): RTCPeerConnection {
    if (this.pc) return this.pc
    const pc = new RTCPeerConnection({ iceServers: ICE_SERVERS, bundlePolicy: 'max-bundle' })
    pc.onicecandidate = (e) => {
      if (!this.sessionId || pc !== this.pc) return
      hub.send({
        type: 'signal',
        session_id: this.sessionId,
        payload: {
          ice: e.candidate
            ? { candidate: e.candidate.candidate, sdpMid: e.candidate.sdpMid, sdpMLineIndex: e.candidate.sdpMLineIndex }
            : null,
        },
      })
    }
    pc.ontrack = () => this.deliverTracks()
    pc.onconnectionstatechange = () => {
      // 'disconnected' often recovers on its own; 'failed' does not, and the BE has no ICE restart,
      // so the way back is a new session.
      if (pc === this.pc && pc.connectionState === 'failed') this.restart()
    }
    this.pc = pc
    return pc
  }

  private async handleOffer(sessionId: string, p: OfferSignal) {
    const pc = this.peer()
    await pc.setRemoteDescription(p.sdp)
    // The offer lists every live track of the session, so it replaces the mapping wholesale.
    this.midBySub = new Map(Object.entries(p.mid_mapping))
    const answer = await pc.createAnswer()
    await pc.setLocalDescription(answer)
    if (pc !== this.pc || sessionId !== this.sessionId) return
    hub.send({
      type: 'signal',
      session_id: sessionId,
      payload: { sdp: { type: 'answer', sdp: answer.sdp! }, negotiation_revision: p.negotiation_revision },
    })
    this.deliverTracks()
  }

  private async addIce(ice: Extract<ServerSignal, { ice: unknown }>['ice']) {
    if (!this.pc) return
    await this.pc.addIceCandidate(ice)
  }

  private deliverTracks() {
    if (!this.pc) return
    const transceivers = this.pc.getTransceivers()
    for (const [sub, listener] of this.listeners) {
      const mid = this.midBySub.get(sub)
      const track = transceivers.find((t) => t.mid === mid)?.receiver.track
      // A reused m-line keeps the same receiver track; a new subscriber still needs it handed over.
      if (track && this.delivered.get(sub) !== track) {
        this.delivered.set(sub, track)
        listener.onTrack(track)
      }
    }
  }

  /** Peer connection is beyond repair: reconnect the WS, which gives a fresh BE session. */
  private restart() {
    this.reset()
    hub.reconnect()
  }

  private reset() {
    this.pc?.close()
    this.pc = null
    this.sessionId = null
    this.midBySub.clear()
    this.delivered.clear()
    this.earlyStates.clear()
    this.chain = Promise.resolve()
    this.newReady()
    this.resetSubs.forEach((fn) => fn())
  }
}

let instance: StreamSession | null = null

/**
 * Singleton shared by store.ts (which must create it before the WS connects, so the one-shot
 * `session` message is not missed) and every WebRtcPlayer.
 */
export function streamSession(): StreamSession {
  instance ??= new StreamSession()
  return instance
}
