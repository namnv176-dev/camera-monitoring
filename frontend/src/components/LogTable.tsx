import { Link } from 'react-router-dom'
import { fmtTime } from '../lib/format'
import type { CameraLog } from '../types'
import { StatusBadge } from './StatusBadge'

interface Props {
  logs: CameraLog[]
  hideCamera?: boolean
  /** camera_id -> display label. Logs only carry the UUID; the caller already has the camera list. */
  cameraLabels?: Record<string, string>
}

export function LogTable({ logs, hideCamera = false, cameraLabels = {} }: Props) {
  if (!logs.length) return <p className="hint">No logs yet.</p>
  return (
    <table className="table">
      <thead>
        <tr>
          <th>Time</th>
          {!hideCamera && <th>Camera</th>}
          <th>State</th>
          <th>Log</th>
        </tr>
      </thead>
      <tbody>
        {logs.map((l) => (
          <tr key={l.id}>
            <td className="nowrap">{fmtTime(l.created_at)}</td>
            {!hideCamera && (
              <td>
                <Link to={`/cameras/${l.camera_id}`}>{cameraLabels[l.camera_id] ?? l.camera_id}</Link>
              </td>
            )}
            <td>
              <StatusBadge state={l.state} showRaw />
            </td>
            <td className="small mono">{l.raw_log ?? ''}</td>
          </tr>
        ))}
      </tbody>
    </table>
  )
}
