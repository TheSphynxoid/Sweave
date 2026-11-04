import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'
import fs from 'fs'
import os from 'os'
import path from 'path'

// 2026-10-02 security pass: /api and /ws require the shared MCP token
// (sweave/web/auth.py). In production the backend serves the SPA and
// mints the sweave_auth cookie on the shell load; in dev VITE serves
// the page, so the backend never sees a non-/api request and the
// browser holds no cookie — every proxied call 401'd and the WS
// badge sat in "reconnecting" forever. The dev proxy is a trusted
// internal client (same trust as the engine sidecar / run.py), so it
// authenticates the same way: read ~/.sweave/mcp_token at config
// load and inject the header on every proxied request. Read at boot —
// a rotated token needs a dev-server restart.
function sweaveDevToken(): string | undefined {
  try {
    const tokenFile = path.join(os.homedir(), '.sweave', 'mcp_token')
    return fs.readFileSync(tokenFile, 'utf-8').trim() || undefined
  } catch {
    return undefined
  }
}

const sweaveToken = sweaveDevToken()

export default defineConfig({
  // R4.1 step 1c: Tailwind v4 is CSS-first; the Vite plugin
  // replaces the PostCSS chain. Drop postcss.config.js + the
  // tailwind.config.js (tokens now live in globals.css @theme).
  plugins: [react(), tailwindcss()],
  resolve: {
    alias: {
      '@': path.resolve(__dirname, './src'),
    },
  },
  server: {
    port: 3000,
    proxy: {
      '/api': {
        target: 'http://localhost:8100',
        changeOrigin: true,
        configure: (proxy) => {
          proxy.on('proxyReq', (proxyReq) => {
            if (sweaveToken) {
              proxyReq.setHeader('X-Sweave-MCP-Token', sweaveToken)
            }
          })
        },
      },
      '/ws': {
        target: 'ws://localhost:8100',
        ws: true,
        changeOrigin: true,
        configure: (proxy) => {
          proxy.on('proxyReqWs', (proxyReq) => {
            if (sweaveToken) {
              proxyReq.setHeader('X-Sweave-MCP-Token', sweaveToken)
            }
          })
        },
      },
    },
  },
})