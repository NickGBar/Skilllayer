export function total(items) {
  return items.reduce((sum, item) => sum + item.price * item.qty, 0)
}

export function discount(amount, percent) {
  if (percent < 0 || percent > 50) throw new RangeError('percent out of range')
  return Math.round((amount * (100 - percent)) / 100)
}

export function formatPrice(cents) {
  return `$${(cents / 100).toFixed(2)}`
}
