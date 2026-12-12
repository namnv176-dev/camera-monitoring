import type { Resolution } from './types'

const env = import.meta.env

export const API_BASE: string = env.VITE_API_BASE || '/api'

export const WS_URL: string =
  env.VITE_WS_URL ||
  `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws`

/** FPS levels selectable per grid tile. Should match the profiles the BE supports. */
export const FPS_OPTIONS = [1, 5, 10, 15, 20, 30]

export const RESOLUTION_OPTIONS: Resolution[] = ['1920x1080', '1280x720', '854x480', '640x360', '426x240']

/** Grid layout: number of columns. 6x6 = 36 tiles >= 32 channels. */
export const GRID_LAYOUTS = [1, 2, 3, 4, 5, 6]

/** STUN/TURN for RTCPeerConnection. Empty is enough on LAN / host network. */
export const ICE_SERVERS: RTCIceServer[] = []
