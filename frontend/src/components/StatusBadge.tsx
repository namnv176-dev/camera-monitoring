import { DISPLAY_LABEL, toDisplayState } from '../lib/format'
import type { ChannelState } from '../types'

export function StatusBadge({ state, showRaw = false }: { state?: ChannelState; showRaw?: boolean }) {
  const d = toDisplayState(state)
  return (
    <span className={`badge badge-${d}`} title={state}>
      {DISPLAY_LABEL[d]}
      {showRaw && state ? <small> ({state})</small> : null}
    </span>
  )
}
