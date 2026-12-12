import { useEffect, useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { deleteCamera, getCamera, getCameraStatus, updateCamera } from '../api/cameras'
import { listCameraLogs } from '../api/cameraLogs'
import { CameraForm, toCameraInput } from '../components/CameraForm'
import { LogTable } from '../components/LogTable'
import { StatusBadge } from '../components/StatusBadge'
import { fmtNum, formatDuration } from '../lib/format'
import { useNow } from '../lib/hooks'
import { useRealtime } from '../realtime/store'
import type { Camera, CameraLog, CameraStatus } from '../types'

/**
 * Camera detail: config, status, worker resources, camera log history.
 * API: get (API-02), status (API-06), update (API-04), delete (API-05),
 * logs?camera_id (API-08); realtime: WS status/stats/metrics.per_worker/camera_log (API-10).
 */
export function CameraDetailPage() {
  const { id = '' } = useParams()
  const nav = useNavigate()
  const now = useNow()
  const [cam, setCam] = useState<Camera | null>(null)
  const [restStatus, setRestStatus] = useState<CameraStatus | null>(null)
  const [logs, setLogs] = useState<CameraLog[]>([])
  const [err, setErr] = useState<string | null>(null)

  const liveStatus = useRealtime((s) => s.status[id])
  const stats = useRealtime((s) => s.stats[id])
  const worker = useRealtime((s) => s.metrics?.per_worker?.[id])
  const liveLogs = useRealtime((s) => s.liveLogs)

  useEffect(() => {
    getCamera(id).then(setCam, (e) => setErr(e.message))
    getCameraStatus(id).then(setRestStatus, () => {})
    listCameraLogs({ camera_id: id, limit: 100 }).then((p) => setLogs(p.items), () => {})
  }, [id])

  const st = liveStatus ?? restStatus
  // WS `status` is only sent on state changes, so its last_frame_at goes stale while a camera streams;
  // the per-second `stats` carries the current value. REST status is the fallback before stats arrive.
  const lastFrameAt = stats?.last_frame_at ?? st?.last_frame_at ?? null
  const known = new Set(logs.map((l) => l.id))
  const mergedLogs = [...liveLogs.filter((l) => l.camera_id === id && !known.has(l.id)), ...logs]

  if (err) return <p className="error">{err}</p>
  if (!cam) return <p>Loading...</p>

  return (
    <div>
      <div className="toolbar">
        <Link to="/cameras">← Back to list</Link>
        <h2>
          {cam.path} · {cam.name}
        </h2>
        <StatusBadge state={cam.enabled ? st?.state : 'DISABLED'} showRaw />
        <span className="spacer" />
        <button onClick={() => getCameraStatus(id).then(setRestStatus)}>Fetch status (REST)</button>
        <button
          className="danger"
          onClick={async () => {
            if (!confirm(`Delete ${cam.path} (${cam.name})?`)) return
            await deleteCamera(id)
            nav('/cameras')
          }}
        >
          Delete
        </button>
      </div>

      <div className="cols">
        <div className="panel">
          <h3>Status</h3>
          <dl className="kv">
            <dt>Uptime</dt>
            <dd>{formatDuration(st?.connected_since ? now - st.connected_since : null)}</dd>
            <dt>Reconnects</dt>
            <dd>{st?.reconnect_count ?? 0}</dd>
            <dt>Last frame</dt>
            <dd>{lastFrameAt ? `${(Math.max(0, now - lastFrameAt) / 1000).toFixed(1)}s ago` : '—'}</dd>
            <dt>Last error</dt>
            <dd>{st?.last_error ?? '—'}</dd>
            <dt>Ingest / Decode FPS</dt>
            <dd>
              {fmtNum(stats?.ingest_fps, 1)} / {fmtNum(stats?.decode_fps, 1)}
            </dd>
            <dt>Active profiles</dt>
            <dd>
              {stats && Object.keys(stats.out_fps).length
                ? Object.entries(stats.out_fps)
                    .map(([p, v]) => `@${p}: ${v.toFixed(1)}`)
                    .join(', ')
                : 'no viewers'}
            </dd>
            <dt>Worker CPU / RSS</dt>
            <dd>
              {fmtNum(worker?.cpu, 1, '%')} / {fmtNum(worker?.rss_mb, 0, ' MB')}
            </dd>
          </dl>
        </div>

        <div className="panel">
          <h3>Config</h3>
          <CameraForm
            key={cam.updated_at}
            initial={toCameraInput(cam)}
            submitLabel="Save (applies live)"
            onSubmit={async (v) => setCam(await updateCamera(id, v))}
          />
        </div>
      </div>

      <div className="panel">
        <h3>Camera log</h3>
        <LogTable logs={mergedLogs} hideCamera />
      </div>
    </div>
  )
}
