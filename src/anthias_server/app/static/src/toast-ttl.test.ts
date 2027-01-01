import { expect, test } from 'bun:test'

import { CONFIRMATION_TTL_MS, toastTtl } from './toast-ttl'

test('errors stay until dismissed', () => {
  expect(toastTtl('error')).toBe(0)
})

test('confirmations time out', () => {
  expect(toastTtl('success')).toBe(CONFIRMATION_TTL_MS)
  expect(toastTtl('info')).toBe(CONFIRMATION_TTL_MS)
})

test('an explicit time wins', () => {
  expect(toastTtl('error', 9000)).toBe(9000)
  expect(toastTtl('success', 0)).toBe(0)
})
