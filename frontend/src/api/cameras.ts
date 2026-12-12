import type { Camera, CameraInput, CameraStatus } from '../types'
import { http } from './http'

/** API-01: GET /api/cameras -> Camera[] */
export function listCameras(): Promise<Camera[]> {
  return http<Camera[]>('/cameras')
}

/** API-02: GET /api/cameras/{id} -> Camera */
export function getCamera(id: string): Promise<Camera> {
  return http<Camera>(`/cameras/${encodeURIComponent(id)}`)
}

/** API-03: POST /api/cameras body=CameraInput -> 201 Camera */
export function createCamera(input: CameraInput): Promise<Camera> {
  return http<Camera>('/cameras', { method: 'POST', body: JSON.stringify(input) })
}

/**
 * API-04: PATCH /api/cameras/{id} body=Partial<CameraInput> -> Camera
 * The BE hot-applies this to the running stream: fps/resolution change live, rtsp_url or path
 * (the two halves of source_url) restarts ingest. The FE sees the result via WS "status"/"camera_changed".
 */
export function updateCamera(id: string, patch: Partial<CameraInput>): Promise<Camera> {
  return http<Camera>(`/cameras/${encodeURIComponent(id)}`, {
    method: 'PATCH',
    body: JSON.stringify(patch),
  })
}

/** API-05: DELETE /api/cameras/{id} -> 204 */
export function deleteCamera(id: string): Promise<void> {
  return http<void>(`/cameras/${encodeURIComponent(id)}`, { method: 'DELETE' })
}

/**
 * API-06: GET /api/cameras/{id}/status -> CameraStatus
 * The UI mostly gets status over WS; this endpoint is used by the detail page (manual refresh)
 * and covers the "look up each camera's status" requirement.
 */
export function getCameraStatus(id: string): Promise<CameraStatus> {
  return http<CameraStatus>(`/cameras/${encodeURIComponent(id)}/status`)
}
