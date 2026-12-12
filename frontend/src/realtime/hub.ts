// A single WebSocket for the whole app, multiplexed by `type`
// (status / stats / metrics / camera_log / session / signal ...). See types.ts: ServerMessage, ClientMessage.
import { WS_URL } from '../config'
import type { ClientMessage, ServerMessage, WsState } from '../types'

export interface RealtimeHub {
  connect(): void
  close(): void
  send(msg: ClientMessage): void
  /** Drop the socket and connect again now (a new socket = a new BE streaming session). */
  reconnect(): void
  subscribe(fn: (msg: ServerMessage) => void): () => void
  onState(fn: (s: WsState) => void): () => void
  readonly state: WsState
}

/**
 * WebSocket /ws
 * - Right after connect, the BE sends a `snapshot` (status + stats + metrics of every camera), then a
 *   `session` with the id of this connection's WebRTC session (webrtc/session.ts).
 * - After that it only sends deltas: `status`, `stats` (~1s), `metrics` (~1s), `camera_log`,
 *   `camera_changed`, and the session's `signal` / `track_state` / `session_state`.
 * - The client sends only `signal` (SDP answer, ICE); tracks are added over REST (api/stream.ts).
 * - On disconnect: auto-reconnect with 1→10s backoff. The BE closes the session with the socket, so
 *   after a reconnect every tile subscribes again on the new session.
 */
class WsHub implements RealtimeHub {
  private ws: WebSocket | null = null
  private subs = new Set<(m: ServerMessage) => void>()
  private stateSubs = new Set<(s: WsState) => void>()
  private retry = 0
  private timer: number | undefined
  private closedByUser = false
  state: WsState = 'closed'

  connect() {
    this.closedByUser = false
    this.setState('connecting')
    const ws = new WebSocket(WS_URL)
    this.ws = ws
    ws.onopen = () => {
      this.retry = 0
      this.setState('open')
    }
    ws.onmessage = (e) => {
      let msg: ServerMessage
      try {
        msg = JSON.parse(e.data)
      } catch {
        console.warn('[ws] bad message', e.data)
        return
      }
      this.subs.forEach((fn) => fn(msg))
    }
    ws.onclose = () => {
      this.ws = null
      this.setState('closed')
      if (this.closedByUser) return
      const wait = Math.min(10_000, 1000 * 2 ** this.retry++)
      this.timer = window.setTimeout(() => this.connect(), wait)
    }
    ws.onerror = () => ws.close()
  }

  close() {
    this.closedByUser = true
    clearTimeout(this.timer)
    this.ws?.close()
  }

  send(msg: ClientMessage) {
    // No outbox: every client message belongs to the session of the socket it was meant for, and that
    // session ends when the socket closes, so a queued answer/candidate would only be rejected later.
    if (this.ws?.readyState === WebSocket.OPEN) this.ws.send(JSON.stringify(msg))
  }

  reconnect() {
    if (!this.ws) return // already reconnecting
    this.retry = 0
    this.ws.close() // onclose schedules the reconnect (closedByUser stays false)
  }

  subscribe(fn: (m: ServerMessage) => void) {
    this.subs.add(fn)
    return () => this.subs.delete(fn)
  }

  onState(fn: (s: WsState) => void) {
    this.stateSubs.add(fn)
    return () => this.stateSubs.delete(fn)
  }

  private setState(s: WsState) {
    this.state = s
    this.stateSubs.forEach((fn) => fn(s))
  }
}

export const hub: RealtimeHub = new WsHub()
