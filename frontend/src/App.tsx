import { NavLink, Navigate, Route, Routes } from 'react-router-dom'
import { MetricsBar } from './components/MetricsBar'
import { Toasts } from './components/Toasts'
import { CameraDetailPage } from './pages/CameraDetailPage'
import { CamerasPage } from './pages/CamerasPage'
import { EventsPage } from './pages/EventsPage'
import { MonitorPage } from './pages/MonitorPage'

export function App() {
  return (
    <div className="app">
      <header className="header">
        <b className="brand">Camera Monitor</b>
        <nav>
          <NavLink to="/monitor">Monitor</NavLink>
          <NavLink to="/cameras">Cameras</NavLink>
          <NavLink to="/events">Events</NavLink>
        </nav>
        <span className="spacer" />
        <MetricsBar />
      </header>
      <main className="main">
        <Routes>
          <Route path="/" element={<Navigate to="/monitor" replace />} />
          <Route path="/monitor" element={<MonitorPage />} />
          <Route path="/cameras" element={<CamerasPage />} />
          <Route path="/cameras/:id" element={<CameraDetailPage />} />
          <Route path="/events" element={<EventsPage />} />
          <Route path="*" element={<p>Page not found.</p>} />
        </Routes>
      </main>
      <Toasts />
    </div>
  )
}
