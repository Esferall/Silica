import { defineConfig, type Plugin } from 'vite'
import { readFileSync, readdirSync } from 'node:fs'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'
import path from 'node:path'

// Ship the exact licenses that accompany the installed browser dependencies.
// Vite injects a module preload polyfill and Tailwind emits CSS outside the JS module graph.
function browserLicenses(): Plugin {
  return {
    name: 'silica-browser-licenses',
    apply: 'build',
    generateBundle(_, bundle) {
      const roots = new Set(['tailwindcss', 'vite', 'react-router-dom'].map(name => path.resolve(__dirname, 'node_modules', name)))
      for (const chunk of Object.values(bundle)) {
        if (chunk.type !== 'chunk') continue
        for (const [id, info] of Object.entries(chunk.modules)) {
          const root = id.match(/^([^\0]+\/node_modules\/(?:@[^/]+\/)?[^/]+)\//)?.[1]
          if (root && info.renderedLength > 0) roots.add(path.normalize(root))
        }
      }
      const notices = new Set<string>()
      for (const root of roots) {
        const { name, version } = JSON.parse(readFileSync(path.join(root, 'package.json'), 'utf8'))
        const file = readdirSync(root).find(f => /^licen[cs]e(\.(md|txt))?$/i.test(f))
        if (!file) this.error('Missing license for ' + name)
        let license = readFileSync(path.join(root, file), 'utf8').replace(/\r\n/g, '\n')
        if (name === 'vite') license = license.split('# Licenses of bundled dependencies')[0]
        notices.add(name + ' ' + version + '\n\n' + license.trim())
      }
      this.emitFile({
        type: 'asset',
        fileName: 'THIRD_PARTY_NOTICES.txt',
        source: 'Silica WebUI — third-party notices\n\n' + [...notices].sort().join('\n\n-----\n\n') + '\n',
      })
    },
  }
}

export default defineConfig({
  plugins: [react(), tailwindcss(), browserLicenses()],
  resolve: {
    alias: {
      '@': path.resolve(__dirname, 'src'),
    },
  },
  base: '/',
  server: {
    port: 7999,
    proxy: {
      '/source': { target: 'http://127.0.0.1:18780', changeOrigin: true },
      '/api': {
        target: 'http://127.0.0.1:18780',
        changeOrigin: true,
      },
    },
  },
  build: {
    outDir: path.resolve(__dirname, '../src/maibot_mcp/webui/static'),
    emptyOutDir: true,
    sourcemap: false,
    // Keep shared icons together instead of one request per icon per route.
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (id.includes('/lucide-react/')) return 'icons'
        },
      },
    },
  },
})
