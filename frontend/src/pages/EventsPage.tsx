import { useEffect, useMemo, useState } from 'react'
import { listCameraLogs } from '../api/cameraLogs'
import { LogTable } from '../components/LogTable'
import { useCameras } from '../lib/hooks'
import { useRealtime } from '../realtime/store'
import type { CameraLog } from '../types'

const PAGE = 50

/**
 * Camera log for all cameras (camera_logs table).
 * API: GET /api/cameras/logs (API-08) for history + offset pagination; WS "camera_log" (API-10)
 * pushes new rows to the top.
 */
export function EventsPage() {
  const { cameras } = useCameras()
  const [cameraId, setCameraId] = useState('')
  const [logs, setLogs] = useState<CameraLog[]>([])
  const [total, setTotal] = useState(0)
  const [loading, setLoading] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const liveLogs = useRealtime((s) => s.liveLogs)
  const [since] = useState(() => Date.now())

  const labels = useMemo(() => Object.fromEntries(cameras.map((c) => [c.id, `${c.path} · ${c.name}`])), [cameras])

  useEffect(() => {
    setLoading(true)
    setErr(null)
    listCameraLogs({ camera_id: cameraId || undefined, limit: PAGE })
      .then((page) => {
        setLogs(page.items)
        setTotal(page.total)
      }, (e) => setErr((e as Error).message))
      .finally(() => setLoading(false))
  }, [cameraId])

  async function loadMore() {
    // Offset = rows already fetched. Rows inserted since the first page shift the window down,
    // so the next page may repeat a few rows; dedupe by id instead of tracking a cursor.
    const page = await listCameraLogs({ camera_id: cameraId || undefined, limit: PAGE, offset: logs.length })
    setLogs((prev) => {
      const seen = new Set(prev.map((l) => l.id))
      return [...prev, ...page.items.filter((l) => !seen.has(l.id))]
    })
    setTotal(page.total)
  }

  const known = new Set(logs.map((l) => l.id))
  const fresh = liveLogs.filter(
    (l) => !known.has(l.id) && (!cameraId || l.camera_id === cameraId) && new Date(l.created_at).getTime() >= since,
  )
  const all = [...fresh, ...logs]

  return (
    <div>
      <div className="toolbar">
        <h2>Camera logs</h2>
        <select value={cameraId} onChange={(e) => setCameraId(e.target.value)}>
          <option value="">All cameras</option>
          {cameras.map((c) => (
            <option key={c.id} value={c.id}>
              {c.path} · {c.name}
            </option>
          ))}
        </select>
        <span className="hint">
          {logs.length}/{total}
          {fresh.length ? ` · +${fresh.length} new (realtime)` : ''}
        </span>
      </div>
      {err && <p className="error">{err}</p>}
      {loading ? <p>Loading...</p> : <LogTable logs={all} cameraLabels={labels} />}
      {!loading && logs.length < total && <button onClick={loadMore}>Load more</button>}
    </div>
  )
}
