import type { ChannelState, DisplayState } from '../types'

export function toDisplayState(s: ChannelState | undefined): DisplayState {
  switch (s) {
    case 'CONNECTED':
      return 'connected'
    case 'RECONNECTING':
    case 'RESTARTING':
    case 'CONNECTING':
      return 'reconnecting'
    case 'DISABLED':
      return 'disabled'
    default:
      return 'lost'
  }
}

export const DISPLAY_LABEL: Record<DisplayState, string> = {
  connected: 'Connected',
  reconnecting: 'Reconnecting',
  lost: 'Disconnected',
  disabled: 'Disabled',
}

export function formatDuration(ms: number | null | undefined): string {
  if (ms == null || ms < 0) return '—'
  const s = Math.floor(ms / 1000)
  const d = Math.floor(s / 86400)
  const h = Math.floor((s % 86400) / 3600)
  const m = Math.floor((s % 3600) / 60)
  const sec = s % 60
  const hms = [h, m, sec].map((v) => String(v).padStart(2, '0')).join(':')
  return d > 0 ? `${d}d ${hms}` : hms
}

export function fmtNum(v: number | null | undefined, digits = 0, suffix = ''): string {
  return v == null || Number.isNaN(v) ? '—' : `${v.toFixed(digits)}${suffix}`
}

// Pinned to an English locale: a bare toLocaleString() follows the browser language, so a
// Vietnamese-locale browser rendered dates like "11 thg 12, 2026" inside an otherwise English UI.
// 24-hour clock because log timestamps are compared at a glance and AM/PM adds noise.
const TIME_FMT = new Intl.DateTimeFormat('en-US', {
  dateStyle: 'medium',
  timeStyle: 'medium',
  hourCycle: 'h23',
})

export function fmtTime(iso: string): string {
  return TIME_FMT.format(new Date(iso))
}
