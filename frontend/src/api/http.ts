import { API_BASE } from '../config'

export class ApiError extends Error {
  constructor(public status: number, message: string, public body?: unknown) {
    super(message)
  }
}

/** fetch wrapper: JSON in/out, throws ApiError when !ok. */
export async function http<T>(path: string, init: RequestInit = {}): Promise<T> {
  const res = await fetch(`${API_BASE}${path}`, {
    ...init,
    headers: { 'Content-Type': 'application/json', ...(init.headers || {}) },
  })
  if (!res.ok) {
    let body: unknown
    try {
      body = await res.json()
    } catch {
      /* ignore */
    }
    // FastAPI returns errors as { detail: string | [{msg,...}] }
    const detail = (body as { detail?: unknown })?.detail
    const msg =
      typeof detail === 'string'
        ? detail
        : Array.isArray(detail)
          ? detail.map((d) => d?.msg).join('; ')
          : res.statusText
    throw new ApiError(res.status, msg, body)
  }
  if (res.status === 204) return undefined as T
  return res.json() as Promise<T>
}
