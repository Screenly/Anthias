// How long a toast stays up. Confirmations (success, info) go after
// four seconds: what they confirm is already on the page. An error
// stays until it is dismissed, so it can be read at any pace (WCAG
// 2.2.1, Timing Adjustable). A caller can still pass its own time.
export type ToastKind = 'success' | 'error' | 'info'

export const CONFIRMATION_TTL_MS = 4000

export function toastTtl(kind: ToastKind, ttlMs?: number): number {
  if (ttlMs !== undefined) return ttlMs
  return kind === 'error' ? 0 : CONFIRMATION_TTL_MS
}
