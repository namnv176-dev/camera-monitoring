// Global runtime store, updated from the WS hub. Components read it through the hooks below.
import { useSyncExternalStore } from 'react'
import { getMetrics } from '../api/metrics'
import type { CameraLog, CameraStats, CameraStatus, ServerMessage, SystemMetrics, WsState } from '../types'
import { streamSession } from '../webrtc/session'
import { hub } from './hub'

export interface Alert {
  id: number
  camera_id: string
  text: string
  level: 'warn' | 'error' | 'ok'
  at: number
}

interface State {
  ws: WsState
  status: Record<string, CameraStatus>
  stats: Record<string, CameraStats>
  metrics: SystemMetrics | null
  liveLogs: CameraLog[] // camera logs received in realtime during this session
  alerts: Alert[]
  /** bumped on every camera_changed -> useCameras refetches */
  camerasVersion: number
}

let state: State = {
  ws: 'closed',
  status: {},
  stats: {},
  metrics: null,
  liveLogs: [],
  alerts: [],
  camerasVersion: 0,
}
const listeners = new Set<() => void>()
let alertSeq = 1

function set(patch: Partial<State>) {
  state = { ...state, ...patch }
  listeners.forEach((l) => l())
}

function handle(msg: ServerMessage) {
  switch (msg.type) {
    case 'snapshot':
      set({
        status: msg.payload.status,
        stats: msg.payload.stats,
        metrics: msg.payload.metrics,
      })
      break
    case 'status':
      set({ status: { ...state.status, [msg.camera_id]: msg.payload } })
      break
    case 'stats':
      set({ stats: { ...state.stats, [msg.camera_id]: msg.payload } })
      break
    case 'metrics':
      set({ metrics: msg.payload })
      break
    case 'camera_log': {
      const log = msg.payload
      const patch: Partial<State> = { liveLogs: [log, ...state.liveLogs].slice(0, 200) }
      // Incident alert (bonus): toast when a log reports a failure state. Logs carry no from_state,
      // so a repeated RECONNECTING log toasts again; acceptable since each one is a real retry.
      if (log.state === 'RECONNECTING' || log.state === 'DISCONNECTED' || log.state === 'RESTARTING') {
        const a: Alert = {
          id: alertSeq++,
          camera_id: log.camera_id,
          text: `${log.state}${log.raw_log ? ` — ${log.raw_log}` : ''}`,
          level: log.state === 'DISCONNECTED' ? 'error' : 'warn',
          at: Date.now(),
        }
        patch.alerts = [a, ...state.alerts].slice(0, 5)
      }
      set(patch)
      break
    }
    case 'camera_changed':
      if (msg.payload.action === 'deleted') {
        const { [msg.camera_id]: _s, ...status } = state.status
        const { [msg.camera_id]: _t, ...stats } = state.stats
        set({ status, stats, camerasVersion: state.camerasVersion + 1 })
      } else set({ camerasVersion: state.camerasVersion + 1 })
      break
    case 'error':
      console.warn('[ws] server error', msg.payload.message)
      break
    // session / signal / track_state / session_state are handled by webrtc/session.ts
  }
}

/**
 * REST fallback for system metrics (API-09) while the WS is not open.
 * Polling only while disconnected keeps the steady state at one source (WS push) and avoids
 * two writers racing on `metrics`. The interval is slower than the WS cadence on purpose: it
 * is a degraded mode and the WS reconnect backoff tops out at 10 s anyway.
 */
const METRICS_POLL_MS = 3000
let metricsTimer: number | undefined

async function pollMetrics() {
  try {
    const m = await getMetrics()
    // The WS may have reconnected while the request was in flight; its data is fresher.
    if (state.ws !== 'open') set({ metrics: m })
  } catch {
    // BE unreachable too: drop the last value so the bar shows N/A instead of stale numbers.
    if (state.ws !== 'open') set({ metrics: null })
  }
}

function syncMetricsPolling(ws: WsState) {
  if (ws === 'open') {
    clearInterval(metricsTimer)
    metricsTimer = undefined
  } else if (metricsTimer === undefined) {
    pollMetrics()
    metricsTimer = window.setInterval(pollMetrics, METRICS_POLL_MS)
  }
}

let started = false
export function startRealtime() {
  if (started) return
  started = true
  hub.onState((ws) => {
    set({ ws })
    syncMetricsPolling(ws)
  })
  hub.subscribe(handle)
  // Before connect: the `session` message arrives once per socket, right after the snapshot, and the
  // shared peer connection must be listening by then.
  streamSession()
  hub.connect()
}

export function dismissAlert(id: number) {
  set({ alerts: state.alerts.filter((a) => a.id !== id) })
}

function subscribe(fn: () => void) {
  listeners.add(fn)
  return () => listeners.delete(fn)
}

export function useRealtime<T>(selector: (s: State) => T): T {
  return useSyncExternalStore(subscribe, () => selector(state))
}
