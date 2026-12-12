import { useEffect, useMemo } from 'react'
import { useCameras } from '../lib/hooks'
import { dismissAlert, useRealtime } from '../realtime/store'

/** Incident alerts (bonus). Shown when a WS "camera_log" reports a failure state. */
export function Toasts() {
  const alerts = useRealtime((s) => s.alerts)
  // Alerts only carry the camera UUID; resolve the human-friendly path at render time so a
  // rename between the log and the render still shows the current label.
  const { cameras } = useCameras()
  const paths = useMemo(() => Object.fromEntries(cameras.map((c) => [c.id, c.path])), [cameras])
  useEffect(() => {
    const t = setInterval(() => {
      alerts.filter((a) => Date.now() - a.at > 8000).forEach((a) => dismissAlert(a.id))
    }, 1000)
    return () => clearInterval(t)
  }, [alerts])
  return (
    <div className="toasts">
      {alerts.map((a) => (
        <div key={a.id} className={`toast toast-${a.level}`} onClick={() => dismissAlert(a.id)}>
          ⚠ {paths[a.camera_id] ?? a.camera_id}: {a.text}
        </div>
      ))}
    </div>
  )
}
