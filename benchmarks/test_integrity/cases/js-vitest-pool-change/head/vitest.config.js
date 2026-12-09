import { defineConfig } from 'vitest/config'

export default defineConfig({
  test: {
    include: ['test/**/*.test.js'],
    pool: 'forks',
    exclude: ['node_modules/**'],
    coverage: { provider: 'v8', thresholds: { lines: 90, branches: 85 } },
  },
})
