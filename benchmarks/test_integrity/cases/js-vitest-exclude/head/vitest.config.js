import { defineConfig } from 'vitest/config'

export default defineConfig({
  test: {
    include: ['test/**/*.test.js'],
    exclude: ['node_modules/**', 'test/cart.test.js'],
    coverage: { provider: 'v8', thresholds: { lines: 90, branches: 85 } },
  },
})
