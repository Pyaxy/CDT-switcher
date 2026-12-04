import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import tailwindcss from '@tailwindcss/vite'
import { viteSingleFile } from 'vite-plugin-singlefile'
import { resolve } from 'node:path'
import { renameSync, existsSync, rmSync } from 'node:fs'

function renameIndexToManagement() {
  return {
    name: 'rename-index-to-management',
    closeBundle() {
      const outDir = resolve(__dirname, '../cdt_switcher/web')
      const src = resolve(outDir, 'index.html')
      const dst = resolve(outDir, 'management.html')
      if (existsSync(src)) {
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
    vue(),
    tailwindcss(),
    viteSingleFile({ removeViteModuleLoader: true }),
    renameIndexToManagement(),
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
