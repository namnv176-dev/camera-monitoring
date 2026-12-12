import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// Backend (FastAPI) runs on :8000 by default. Proxy so the FE calls /api and /ws on the same origin.
export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: {
      '/api': 'http://127.0.0.1:8000',
      '/ws': { target: 'ws://127.0.0.1:8000', ws: true },
    },
  },
})
