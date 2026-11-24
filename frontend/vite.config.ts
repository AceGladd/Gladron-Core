import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { defineConfig, normalizePath } from 'vite';
import react from '@vitejs/plugin-react';
import tailwindcss from '@tailwindcss/vite';

const __dirname = path.dirname(fileURLToPath(import.meta.url));

const monacoPurifier = path.resolve(__dirname, './src/monacoDomPurify.ts');

export default defineConfig({
  plugins: [
    react(),
    tailwindcss(),
    {
      name: 'verify-monaco-sanitizer',
      apply: 'build',
      generateBundle(_options, bundle) {
        const modules = Object.values(bundle).flatMap((chunk) =>
          chunk.type === 'chunk' ? Object.keys(chunk.modules).map(normalizePath) : [],
        );
        const vendored = '/monaco-editor/esm/vs/base/browser/dompurify/dompurify.js';
        if (modules.some((id) => id.endsWith(vendored)) || !modules.includes(normalizePath(monacoPurifier))) {
          this.error('The Monaco build must use the pinned sanitizer adapter.');
        }
      },
    },
  ],
  resolve: {
    alias: [
      { find: /^\.\/dompurify\/dompurify\.js$/, replacement: monacoPurifier },
      { find: '@', replacement: path.resolve(__dirname, './src') },
    ],
  },
  server: {
    host: '127.0.0.1',
    port: 5173,
    strictPort: true,
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:8420',
        changeOrigin: true,
      },
      '/ws': {
        target: 'http://127.0.0.1:8420',
        ws: true,
      },
    },
  },
  build: {
    target: 'es2022',
    sourcemap: false,
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (id.includes("monaco-editor") || id.includes("@monaco-editor")) {
            return "monaco";
          }
        },
      },
    },
  },
});
