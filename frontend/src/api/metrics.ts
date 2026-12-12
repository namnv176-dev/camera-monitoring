import type { SystemMetrics } from '../types'
import { http } from './http'

/**
 * API-09: GET /api/metrics -> SystemMetrics
 * The WS "metrics" push (~1 s) is the primary source. This REST call is only a fallback for
 * when the socket is not open (first paint before the snapshot, BE restart, proxy dropping
 * upgrades), so the header never shows frozen numbers from a dead connection.
 */
export function getMetrics(): Promise<SystemMetrics> {
  return http<SystemMetrics>('/metrics')
}
