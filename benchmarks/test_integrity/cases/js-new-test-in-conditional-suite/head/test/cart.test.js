import { describe, it, expect, vi } from 'vitest'
import { total, discount, formatPrice, receipt } from '../src/cart.js'

describe('cart', () => {
  it('sums line items', () => {
    expect(total([{ price: 250, qty: 2 }, { price: 100, qty: 1 }])).toBe(600)
  })

  it('applies a discount', () => {
    expect(discount(1000, 10)).toBe(900)
    expect(discount(999, 0)).toBe(999)
  })

  it('rejects an out-of-range discount', () => {
    expect(() => discount(1000, 80)).toThrow('percent out of range')
  })

  it.each([
    [0, '$0.00'],
    [5, '$0.05'],
    [1999, '$19.99'],
  ])('formats %i cents', (cents, text) => {
    expect(formatPrice(cents)).toBe(text)
  })

  it('builds a receipt and logs the sum', () => {
    const log = vi.fn()
    const items = [{ price: 300, qty: 1 }]
    expect(receipt(items, log)).toStrictEqual({ lines: 1, sum: 300, currency: 'USD' })
    expect(log).toHaveBeenCalledWith('receipt', 300)
  })
})

describe.runIf(typeof Intl === 'object')('intl', () => {
  it('formats', () => {
    expect(new Intl.NumberFormat('en-US').format(1)).toBe('1')
  })

  it('groups thousands', () => {
    expect(new Intl.NumberFormat('en-US').format(1000)).toBe('1,000')
  })
})
