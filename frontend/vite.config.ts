import path from 'node:path'

import react from '@vitejs/plugin-react'
import { defineConfig } from 'vitest/config'

import { thirdPartyNotices } from './scripts/third-party-notices.mjs'

const outputDirectory = process.env.ML_FRONTEND_OUT_DIR ?? 'dist'
const noticesOutput = process.env.ML_FRONTEND_NOTICES_OUT ?? 'build-notices/browser-packages.json'

export default defineConfig({
  base: '/assets/review-app/',
  plugins: [react(), thirdPartyNotices({ output: path.resolve(process.cwd(), noticesOutput) })],
  build: {
    outDir: path.resolve(process.cwd(), outputDirectory),
    emptyOutDir: true,
    manifest: true,
    sourcemap: false,
    rolldownOptions: {
      output: {
        entryFileNames: 'assets/[name]-[hash].js',
        chunkFileNames: 'assets/[name]-[hash].js',
        assetFileNames: 'assets/[name]-[hash][extname]',
      },
    },
  },
  test: {
    environment: 'jsdom',
    setupFiles: ['./tests/setup.ts'],
    clearMocks: true,
    restoreMocks: true,
  },
})
