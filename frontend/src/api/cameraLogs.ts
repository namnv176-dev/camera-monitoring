import type { CameraLogPage } from '../types'
import { http } from './http'

export interface CameraLogQuery {
  /** Filter by camera UUID. The BE rejects camera_id + path together (422), so pass at most one. */
  camera_id?: string
  path?: string
  limit?: number // 1..500, BE default 50
  offset?: number
}

/**
 * API-08: GET /api/cameras/logs?camera_id=|path=&limit=&offset= -> CameraLogPage (newest first).
 * Offset pagination (not keyset) because the BE returns `total`, which the UI uses to decide
 * whether "Load more" is still useful. New rows arriving over WS while paging can shift offsets;
 * callers dedupe by `id` to absorb that.
 */
export function listCameraLogs(q: CameraLogQuery = {}): Promise<CameraLogPage> {
  const params = new URLSearchParams()
  if (q.camera_id) params.set('camera_id', q.camera_id)
  else if (q.path) params.set('path', q.path)
  if (q.limit) params.set('limit', String(q.limit))
  if (q.offset) params.set('offset', String(q.offset))
  const qs = params.toString()
  return http<CameraLogPage>(`/cameras/logs${qs ? `?${qs}` : ''}`)
}
