import { useEffect, useRef, useState } from 'react'
import { FPS_OPTIONS } from '../config'
import { fmtNum, formatDuration } from '../lib/format'
import { useNow } from '../lib/hooks'
import { useRealtime } from '../realtime/store'
import type { Camera, ClientStats } from '../types'
import { createPlayer, type Player, type PlayerState } from '../webrtc/player'
import { StatusBadge } from './StatusBadge'

interface Props {
  index: number
  camera: Camera | null
  fps: number
  cameras: Camera[]
  onChangeCamera: (id: string | null) => void
  onChangeFps: (fps: number) => void
}

/**
 * One grid tile = one track of the tab's single PeerConnection (webrtc/session.ts).
 * - Change camera => DELETE the old camera's track, POST the new one (/api/stream/{camera_id}).
 * - Change FPS    => PATCH /api/stream/{camera_id}, NO renegotiation.
 * - Status / uptime / reconnects come from WS "status"; server FPS from WS "stats";
 *   received FPS + latency are measured on the client with getStats().
 */
export function VideoTile({ index, camera, fps, cameras, onChangeCamera, onChangeFps }: Props) {
  const videoRef = useRef<HTMLVideoElement>(null)
  const playerRef = useRef<Player | null>(null)
  const fpsRef = useRef(fps)
  fpsRef.current = fps
  const [pState, setPState] = useState<PlayerState>('idle')
  const [pErr, setPErr] = useState<string | undefined>()
  const [cstats, setCstats] = useState<ClientStats | null>(null)

  const camId = camera?.id ?? null
  const enabled = camera?.enabled ?? false
  const status = useRealtime((s) => (camId ? s.status[camId] : undefined))
  const sstats = useRealtime((s) => (camId ? s.stats[camId] : undefined))
  const now = useNow()

  // Player lifecycle is tied to (camera id, enabled) only. The BE track is addressed by camera id, and a
  // changed rtsp_url/path only hot-swaps the ingest behind it (track and PC stay), so the URL must not
  // be a dependency: tearing the player down would cost a DELETE + POST + renegotiation and a black
  // tile for nothing.
  useEffect(() => {
    if (!camId || !enabled) return
    const p = createPlayer(camId, fpsRef.current, {
      onStream: (s) => {
        if (videoRef.current) videoRef.current.srcObject = s
      },
      onState: (s, err) => {
        setPState(s)
        setPErr(err)
      },
      onStats: setCstats,
    })
    playerRef.current = p
    p.start()
    return () => {
      p.stop()
      playerRef.current = null
      setCstats(null)
    }
  }, [camId, enabled])

  // Hot FPS change
  useEffect(() => {
    playerRef.current?.setFps(fps)
  }, [fps])

  const uptime = status?.connected_since ? now - status.connected_since : null
  const outFps = sstats?.out_fps?.[String(fps)]

  return (
    <div className="tile">
      <div className="tile-head">
        <span className="tile-idx">#{index + 1}</span>
        <select value={camId ?? ''} onChange={(e) => onChangeCamera(e.target.value || null)}>
          <option value="">— empty —</option>
          {cameras.map((c) => (
            <option key={c.id} value={c.id}>
              {c.path} · {c.name}
            </option>
          ))}
        </select>
        <select value={fps} onChange={(e) => onChangeFps(Number(e.target.value))} title="FPS for this tile" disabled={!camera}>
          {FPS_OPTIONS.map((f) => (
            <option key={f} value={f}>
              {f} fps
            </option>
          ))}
        </select>
        {camera && <StatusBadge state={status?.state} />}
      </div>

      <div className="tile-video">
        {camera ? (
          <>
            <video ref={videoRef} autoPlay muted playsInline onDoubleClick={(e) => e.currentTarget.requestFullscreen?.()} />
            {!enabled && <div className="tile-overlay">Camera disabled</div>}
            {enabled && pState !== 'playing' && (
              <div className="tile-overlay">{pState === 'failed' ? `Player error: ${pErr ?? ''} — retrying...` : 'Opening stream...'}</div>
            )}
          </>
        ) : (
          <div className="tile-overlay">Pick a camera</div>
        )}
      </div>

      {camera && (
        <div className="tile-foot">
          <span title="FPS received by the client (getStats)">FPS: <b>{fmtNum(cstats?.fps, 1)}</b></span>
          <span title="Server ingest FPS (probe P1) / profile output FPS">
            Srv: {fmtNum(sstats?.ingest_fps, 0)}→{fmtNum(outFps, 0)}
          </span>
          <span title="Jitter buffer delay (client)">Lat: {fmtNum(cstats?.latency_ms, 0, 'ms')}</span>
          <span title="Continuous uptime">⏱ {formatDuration(uptime)}</span>
          <span title="Reconnect count">↻ {status?.reconnect_count ?? 0}</span>
        </div>
      )}
    </div>
  )
}
