import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'
import { viteSingleFile } from 'vite-plugin-singlefile'
import { resolve } from 'node:path'
import { renameSync, existsSync, rmSync, readFileSync, writeFileSync } from 'node:fs'

function packageManagementHtml() {
  return {
    name: 'rename-index-to-management',
    transformIndexHtml(html: string) {
      const licenses = [
        ['shadcn/ui', 'src/components/ui/LICENSE.md'],
        ['Lucide', 'node_modules/lucide-react/LICENSE'],
      ].map(([name, file]) => name + '\n' + readFileSync(resolve(__dirname, file), 'utf8').trim())
      return html.replace('</head>', () => `<!-- ${licenses.join('\n\n')}\n-->\n</head>`)
    },
    closeBundle() {
      const outDir = resolve(__dirname, '../cdt_switcher/web')
      const src = resolve(outDir, 'index.html')
      const dst = resolve(outDir, 'management.html')
      if (existsSync(src)) {
        const html = readFileSync(src, 'utf8')
        writeFileSync(src, html.replace(/^[ \t]+$/gm, ''))
        if (existsSync(dst)) {
          rmSync(dst)
        }
        renameSync(src, dst)
      }
    },
  }
}

export default defineConfig({
  plugins: [
    react(),
    tailwindcss(),
    viteSingleFile({ removeViteModuleLoader: true }),
    packageManagementHtml(),
  ],
  resolve: {
    alias: {
      '@': resolve(__dirname, 'src'),
    },
  },
  server: {
    port: 5173,
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:8788',
        changeOrigin: false,
      },
    },
  },
  build: {
    outDir: resolve(__dirname, '../cdt_switcher/web'),
    emptyOutDir: false,
    cssCodeSplit: false,
    assetsInlineLimit: 100_000_000,
    target: 'es2020',
    minify: 'esbuild',
    rollupOptions: {
      input: resolve(__dirname, 'index.html'),
      output: {
        inlineDynamicImports: true,
      },
    },
  },
})
