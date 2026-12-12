import { useState, type FormEvent } from 'react'
import { RESOLUTION_OPTIONS } from '../config'
import type { Camera, CameraInput, Resolution } from '../types'

const EMPTY: CameraInput = { name: '', path: '', rtsp_url: 'rtsp://127.0.0.1:8554', resolution: '1280x720', fps: 30, enabled: true }

const PATH_RE = /^[A-Za-z0-9_-]{1,64}$/

/**
 * Project a Camera onto the writable fields. The BE schemas use `extra="forbid"`, so sending the
 * full Camera (id, created_at, ...) back on PATCH would be rejected with 422.
 */
export function toCameraInput(c: Camera | CameraInput): CameraInput {
  return { name: c.name, path: c.path, rtsp_url: c.rtsp_url, resolution: c.resolution, fps: c.fps, enabled: c.enabled }
}

interface Props {
  initial?: CameraInput
  submitLabel: string
  onSubmit: (v: CameraInput) => Promise<void>
  onCancel?: () => void
}

/** Create/edit camera form. Light client-side validation; the BE must still validate (a 422 shows up here). */
export function CameraForm({ initial, submitLabel, onSubmit, onCancel }: Props) {
  const [v, setV] = useState<CameraInput>(initial ?? EMPTY)
  const [err, setErr] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  const set = <K extends keyof CameraInput>(k: K, val: CameraInput[K]) => setV((p) => ({ ...p, [k]: val }))

  async function submit(e: FormEvent) {
    e.preventDefault()
    if (!v.name.trim()) return setErr('Name is required')
    if (!PATH_RE.test(v.path)) return setErr('Path must be 1-64 chars: letters, digits, _ or -')
    if (!/^rtsps?:\/\/.+/.test(v.rtsp_url)) return setErr('RTSP URL must start with rtsp://')
    // Mirrors the BE rule: the server only, because the stream name is taken from Path.
    if (!/^rtsps?:\/\/[^/?#]+\/?$/.test(v.rtsp_url.trim())) return setErr('RTSP server must not contain a path, e.g. rtsp://host:8554 (the stream name goes in Path)')
    if (!(v.fps >= 1 && v.fps <= 60)) return setErr('FPS must be between 1 and 60')
    setBusy(true)
    setErr(null)
    try {
      await onSubmit(toCameraInput({ ...v, name: v.name.trim(), rtsp_url: v.rtsp_url.trim() }))
    } catch (e) {
      setErr((e as Error).message)
    } finally {
      setBusy(false)
    }
  }

  const resOptions = RESOLUTION_OPTIONS.includes(v.resolution) ? RESOLUTION_OPTIONS : [v.resolution, ...RESOLUTION_OPTIONS]

  return (
    <form className="form" onSubmit={submit}>
      <label>
        Name
        <input value={v.name} onChange={(e) => set('name', e.target.value)} placeholder="Main gate" autoFocus />
      </label>
      <label>
        Path
        <input value={v.path} onChange={(e) => set('path', e.target.value.trim())} placeholder="main-gate" />
      </label>
      <label>
        RTSP server
        <input value={v.rtsp_url} onChange={(e) => set('rtsp_url', e.target.value)} placeholder="rtsp://host:8554" />
        {/* Same join as the BE's Camera.source_url, so the user sees the URL that will be ingested before saving. */}
        <span className="small mono">Stream: {v.rtsp_url.trim().replace(/\/+$/, '')}/{v.path || '<path>'}</span>
      </label>
      <div className="row">
        <label>
          Resolution
          <select value={v.resolution} onChange={(e) => set('resolution', e.target.value as Resolution)}>
            {resOptions.map((r) => (
              <option key={r}>{r}</option>
            ))}
          </select>
        </label>
        <label>
          Default FPS
          <input type="number" min={1} max={60} value={v.fps} onChange={(e) => set('fps', Number(e.target.value))} />
        </label>
        <label className="check">
          <input type="checkbox" checked={v.enabled} onChange={(e) => set('enabled', e.target.checked)} />
          Enabled
        </label>
      </div>
      {err && <div className="error">{err}</div>}
      <div className="actions">
        <button type="submit" className="primary" disabled={busy}>
          {busy ? 'Saving...' : submitLabel}
        </button>
        {onCancel && (
          <button type="button" onClick={onCancel}>
            Cancel
          </button>
        )}
      </div>
    </form>
  )
}
