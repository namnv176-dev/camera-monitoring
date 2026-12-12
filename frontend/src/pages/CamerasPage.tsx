import { useState } from 'react'
import { Link } from 'react-router-dom'
import { createCamera, deleteCamera, updateCamera } from '../api/cameras'
import { CameraForm, toCameraInput } from '../components/CameraForm'
import { StatusBadge } from '../components/StatusBadge'
import { formatDuration } from '../lib/format'
import { useCameras, useNow } from '../lib/hooks'
import { useRealtime } from '../realtime/store'
import type { Camera } from '../types'

/**
 * Camera management screen (CRUD).
 * API: list (API-01), create (API-03), update (API-04), delete (API-05).
 * Per-row status/uptime/reconnects come from WS (API-10), no polling.
 */
export function CamerasPage() {
  const { cameras, loading, error, reload } = useCameras()
  const status = useRealtime((s) => s.status)
  const now = useNow()
  const [mode, setMode] = useState<{ kind: 'none' } | { kind: 'create' } | { kind: 'edit'; cam: Camera }>({ kind: 'none' })
  const [q, setQ] = useState('')

  const list = cameras.filter((c) => !q || `${c.path} ${c.name} ${c.source_url}`.toLowerCase().includes(q.toLowerCase()))

  async function toggle(c: Camera) {
    await updateCamera(c.id, { enabled: !c.enabled })
    reload()
  }
  async function remove(c: Camera) {
    if (!confirm(`Delete camera ${c.path} (${c.name})?`)) return
    await deleteCamera(c.id)
    reload()
  }

  return (
    <div>
      <div className="toolbar">
        <h2>Cameras ({cameras.length})</h2>
        <input placeholder="Search by path / name / URL" value={q} onChange={(e) => setQ(e.target.value)} />
        <span className="spacer" />
        <button className="primary" onClick={() => setMode({ kind: 'create' })}>
          + Add camera
        </button>
      </div>

      {mode.kind !== 'none' && (
        <div className="panel">
          <h3>{mode.kind === 'create' ? 'Register RTSP camera' : `Edit ${mode.cam.path}`}</h3>
          {mode.kind === 'edit' && (
            <p className="hint">
              FPS / resolution are the ceiling for every viewer of this camera and apply live to open streams.
              Changing the RTSP URL or path restarts only the ingest; open streams keep playing.
            </p>
          )}
          <CameraForm
            key={mode.kind === 'edit' ? mode.cam.id : 'new'}
            initial={mode.kind === 'edit' ? toCameraInput(mode.cam) : undefined}
            submitLabel={mode.kind === 'create' ? 'Create' : 'Save'}
            onCancel={() => setMode({ kind: 'none' })}
            onSubmit={async (v) => {
              if (mode.kind === 'create') await createCamera(v)
              else await updateCamera(mode.cam.id, v)
              setMode({ kind: 'none' })
              reload()
            }}
          />
        </div>
      )}

      {loading ? (
        <p>Loading...</p>
      ) : error ? (
        <p className="error">{error}</p>
      ) : (
        <table className="table">
          <thead>
            <tr>
              <th>Path</th>
              <th>Name</th>
              <th>RTSP URL</th>
              <th>Resolution</th>
              <th>FPS</th>
              <th>Status</th>
              <th>Uptime</th>
              <th>↻</th>
              <th>Last error</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {list.map((c) => {
              const st = status[c.id]
              return (
                <tr key={c.id} className={c.enabled ? '' : 'muted'}>
                  <td>
                    <Link to={`/cameras/${c.id}`}>{c.path}</Link>
                  </td>
                  <td>{c.name}</td>
                  <td className="mono">{c.source_url}</td>
                  <td>{c.resolution}</td>
                  <td>{c.fps}</td>
                  <td>
                    <StatusBadge state={c.enabled ? st?.state : 'DISABLED'} />
                  </td>
                  <td className="mono">{formatDuration(st?.connected_since ? now - st.connected_since : null)}</td>
                  <td>{st?.reconnect_count ?? 0}</td>
                  <td className="small">{st?.last_error ?? ''}</td>
                  <td className="nowrap">
                    <button onClick={() => setMode({ kind: 'edit', cam: c })}>Edit</button>
                    <button onClick={() => toggle(c)}>{c.enabled ? 'Disable' : 'Enable'}</button>
                    <button className="danger" onClick={() => remove(c)}>
                      Delete
                    </button>
                  </td>
                </tr>
              )
            })}
          </tbody>
        </table>
      )}
    </div>
  )
}
