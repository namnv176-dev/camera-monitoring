import { useMemo } from 'react'
import { VideoTile } from '../components/VideoTile'
import { FPS_OPTIONS, GRID_LAYOUTS } from '../config'
import { useCameras, useLocalStorage } from '../lib/hooks'

/**
 * Grid monitoring screen.
 * Needs: REST GET /cameras (API-01), WS status/stats/metrics (API-10),
 * WebRTC (API-11): one PeerConnection for the whole grid, one track per tile.
 *
 * - NxN grid (1..6 columns, 6x6 = 36 tiles covers 32 channels) + paging.
 * - Only tiles on the current page have a track (off-page tiles DELETE theirs),
 *   so the browser does not decode all 32 streams when it doesn't need to.
 * - By default tile k shows camera k; picking another camera in a tile stores an override.
 * - Per-tile FPS is kept in localStorage and changed live via PATCH /api/stream/{camera_id}.
 */
export function MonitorPage() {
  const { cameras, loading, error } = useCameras()
  const [cols, setCols] = useLocalStorage('grid.cols', 2)
  const [page, setPage] = useLocalStorage('grid.page', 0)
  const [overrides, setOverrides] = useLocalStorage<Record<number, string | null>>('grid.overrides', {})
  const [fpsMap, setFpsMap] = useLocalStorage<Record<number, number>>('grid.fps', {})

  const perPage = cols * cols
  const enabledCams = useMemo(() => cameras.filter((c) => c.enabled), [cameras])
  const pages = Math.max(1, Math.ceil(enabledCams.length / perPage))
  const curPage = Math.min(page, pages - 1)
  const byId = useMemo(() => new Map(cameras.map((c) => [c.id, c])), [cameras])

  const slots = Array.from({ length: perPage }, (_, i) => {
    const g = curPage * perPage + i
    const camId = g in overrides ? overrides[g] : enabledCams[g]?.id ?? null
    const cam = camId ? byId.get(camId) ?? null : null
    const fps = fpsMap[g] ?? snapFps(cam?.fps ?? 15)
    return { g, cam, fps }
  })

  function setAllFps(fps: number) {
    setFpsMap((m) => {
      const next = { ...m }
      slots.forEach((s) => (next[s.g] = fps))
      return next
    })
  }

  if (loading) return <p>Loading cameras...</p>
  if (error) return <p className="error">Failed to load cameras: {error}</p>

  return (
    <div className="monitor">
      <div className="toolbar">
        <label>
          Grid:{' '}
          <select value={cols} onChange={(e) => (setCols(Number(e.target.value)), setPage(0))}>
            {GRID_LAYOUTS.map((n) => (
              <option key={n} value={n}>
                {n}x{n} ({n * n} tiles)
              </option>
            ))}
          </select>
        </label>
        <label>
          FPS for all tiles:{' '}
          <select value="" onChange={(e) => e.target.value && setAllFps(Number(e.target.value))}>
            <option value="">—</option>
            {FPS_OPTIONS.map((f) => (
              <option key={f} value={f}>
                {f} fps
              </option>
            ))}
          </select>
        </label>
        <button onClick={() => setOverrides({})} title="Clear manual camera picks">
          Reset assignments
        </button>
        <span className="spacer" />
        <button disabled={curPage === 0} onClick={() => setPage(curPage - 1)}>
          ◀
        </button>
        <span>
          Page {curPage + 1}/{pages}
        </span>
        <button disabled={curPage >= pages - 1} onClick={() => setPage(curPage + 1)}>
          ▶
        </button>
      </div>

      <div className="grid" style={{
          gridTemplateColumns: `repeat(${cols}, minmax(0, 1fr))`,
          // fit the whole grid in the viewport: 16:9 video + ~56px tile header/footer
          maxWidth: `calc(((100vh - 120px) / ${cols} - 56px) * 16 / 9 * ${cols})`,
          margin: '0 auto',
        }}>
        {slots.map(({ g, cam, fps }) => (
          <VideoTile
            key={g}
            index={g}
            camera={cam}
            fps={fps}
            cameras={cameras}
            onChangeCamera={(id) => setOverrides((o) => ({ ...o, [g]: id }))}
            onChangeFps={(f) => setFpsMap((m) => ({ ...m, [g]: f }))}
          />
        ))}
      </div>
    </div>
  )
}

function snapFps(f: number) {
  return FPS_OPTIONS.reduce((a, b) => (Math.abs(b - f) < Math.abs(a - f) ? b : a))
}
