import tailwindcss from '@tailwindcss/vite'
import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'

// The dashboard talks to the FaultProof API through /api (proxied in development).
export default defineConfig({
  plugins: [react(), tailwindcss()],
  build: {
    rolldownOptions: {
      // A third-party package (react-compiler-runtime, used by the chart library) starts with a "use no memo"
      // directive that bundling cannot keep. It is a hint for a compiler, not code: drop that one warning only.
      onLog(level, log, handler) {
        if (log.code === 'MODULE_LEVEL_DIRECTIVE' && String(log.id ?? log.message).includes('react-compiler-runtime')) return
        handler(level, log)
      },
    },
  },
  server: {
    port: 5173,
    proxy: {
      '/api': 'http://127.0.0.1:8000',
    },
  },
})
