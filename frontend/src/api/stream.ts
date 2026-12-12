import type { StreamTrack, StreamUpdateResult } from '../types'
import { http } from './http'

// API-11: tracks of this tab's WebRTC session, one per camera. The session itself is opened by the
// WS (/ws sends `session`), and every track added here rides its single RTCPeerConnection.

export interface TrackRequest {
  session_id: string
  /** 0 or omitted = let the BE policy decide (source size / preset bitrate) */
  width?: number
  height?: number
  fps?: number
  bitrate_kbps?: number
}

/** POST /api/stream/{camera_id} -> 201 StreamTrack. 404 unknown camera/session, 409 disabled or already added. */
export function subscribeStream(cameraId: string, body: TrackRequest): Promise<StreamTrack> {
  return http<StreamTrack>(`/stream/${encodeURIComponent(cameraId)}`, { method: 'POST', body: JSON.stringify(body) })
}

/** PATCH /api/stream/{camera_id}: live FPS / size / bitrate change, no renegotiation. Omitted fields keep their value. */
export function updateStream(cameraId: string, body: TrackRequest): Promise<StreamUpdateResult> {
  return http<StreamUpdateResult>(`/stream/${encodeURIComponent(cameraId)}`, {
    method: 'PATCH',
    body: JSON.stringify(body),
  })
}

/** DELETE /api/stream/{camera_id}?session_id= -> 204. The peer connection stays for the other tiles. */
export function unsubscribeStream(cameraId: string, sessionId: string): Promise<void> {
  const q = new URLSearchParams({ session_id: sessionId })
  return http<void>(`/stream/${encodeURIComponent(cameraId)}?${q}`, { method: 'DELETE' })
}
