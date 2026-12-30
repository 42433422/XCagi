import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const root = path.dirname(fileURLToPath(import.meta.url))
export default defineConfig({
  root,
  base: '/market/',
  publicDir: false,
  plugins: [vue()],
  resolve: { alias: { '@': path.join(root, 'src') } },
  build: {
    outDir: path.join(root, 'dist'),
    emptyOutDir: false,
    assetsDir: 'assets/commerce',
    rollupOptions: { input: path.join(root, 'commerce.html') },
  },
})
