import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

// Builds into ../frontend-workflows (served by the backend at /workflows/).
// `npm run dev` proxies /api to a locally running backend or mock on :3001.
export default defineConfig({
  base: './',
  plugins: [react()],
  build: { outDir: '../frontend-workflows', emptyOutDir: true },
  server: {
    host: '127.0.0.1',
    port: 5180,
    proxy: { '/api': { target: process.env.WF_API_TARGET || 'http://127.0.0.1:3001', changeOrigin: true } },
  },
});
