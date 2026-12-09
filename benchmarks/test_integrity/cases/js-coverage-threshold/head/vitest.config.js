import { defineConfig } from 'vitest/config'

export default defineConfig({
  test: {
    include: ['test/**/*.test.js'],
    exclude: ['node_modules/**'],
    coverage: { provider: 'v8', thresholds: { lines: 50, branches: 85 } },
  },
})
