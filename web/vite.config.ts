import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { defineConfig, type Plugin } from 'vite'
import vue from '@vitejs/plugin-vue'

const __dirname = dirname(fileURLToPath(import.meta.url))
const apiTarget = process.env.VITE_API_TARGET || 'http://127.0.0.1:8000'

function adminSpaFallbackPlugin(): Plugin {
  const rewriteAdmin = (
    req: { method?: string; url?: string },
    _res: unknown,
    next: () => void,
  ): void => {
    if (req.method === 'GET' && req.url) {
      const pathname = req.url.split('?')[0] ?? ''
      const isAdminPath = pathname === '/admin' || pathname.startsWith('/admin/')
      const hasFileExt = /\.[a-zA-Z0-9]+$/.test(pathname)
      const isExcluded = /^\/(api|hls|img|assets|@)/.test(pathname)
      if (isAdminPath && !hasFileExt && !isExcluded) {
        req.url = '/admin/index.html'
      }
    }
    next()
  }

  return {
    name: 'wanlong-admin-spa-fallback',
    configureServer(server) {
      server.middlewares.use(rewriteAdmin)
    },
    configurePreviewServer(server) {
      server.middlewares.use(rewriteAdmin)
    },
  }
}

export default defineConfig({
  plugins: [vue(), adminSpaFallbackPlugin()],
  build: {
    outDir: 'dist',
    emptyOutDir: true,
    rollupOptions: {
      input: {
        coach: resolve(__dirname, 'index.html'),
        admin: resolve(__dirname, 'admin/index.html'),
      },
    },
  },
  server: {
    host: '127.0.0.1',
    port: 5173,
    proxy: {
      '/api': {
        target: apiTarget,
        changeOrigin: true,
      },
      '/hls': {
        target: apiTarget,
        changeOrigin: true,
      },
      '/img': {
        target: apiTarget,
        changeOrigin: true,
      },
    },
  },
})
