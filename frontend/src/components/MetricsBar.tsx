import { fmtNum } from '../lib/format'
import { useRealtime } from '../realtime/store'

function Meter({ label, value, extra }: { label: string; value: number | null | undefined; extra?: string }) {
  const pct = value == null ? 0 : Math.min(100, Math.max(0, value))
  const level = pct > 85 ? 'hi' : pct > 60 ? 'mid' : 'lo'
  return (
    <div className="meter" title={extra}>
      <span className="meter-label">{label}</span>
      <span className="meter-track">
        <span className={`meter-fill meter-${level}`} style={{ width: `${pct}%` }} />
      </span>
      <span className="meter-value">{value == null ? 'N/A' : fmtNum(value, 0, '%')}</span>
    </div>
  )
}

/** Server CPU / GPU / Memory. Source: WS "metrics" (API-10), REST GET /api/metrics while WS is down (API-09). */
export function MetricsBar() {
  const m = useRealtime((s) => s.metrics)
  const ws = useRealtime((s) => s.ws)
  const status = useRealtime((s) => s.status)
  const all = Object.values(status)
  const connected = all.filter((s) => s.state === 'CONNECTED').length
  return (
    <div className="metrics">
      <Meter label="CPU" value={m?.cpu} />
      <Meter label="GPU" value={m?.gpu} />
      <Meter
        label="RAM"
        value={m?.mem}
        extra={m?.mem_used_mb ? `${fmtNum(m.mem_used_mb / 1024, 1)} / ${fmtNum((m.mem_total_mb ?? 0) / 1024, 1)} GB` : undefined}
      />
      <span className="chip">
        Channels: <b>{connected}</b>/{all.length}
      </span>
      <span className={`chip ws-${ws}`}>WS: {ws}</span>
    </div>
  )
}
