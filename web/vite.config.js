import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

export default defineConfig({
  plugins: [vue()],
  server: {
    proxy: Object.fromEntries(['/account', '/settings', '/models', '/chat', '/workflows', '/events', '/revert', '/trace', '/players'].map(path => [path, 'http://127.0.0.1:8080'])),
  },
})
