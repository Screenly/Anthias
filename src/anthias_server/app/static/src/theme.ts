/*
 * Colour theme: Light, Dark or System (the default).
 *
 * Loaded as a plain blocking <script> at the top of <head> in every root
 * template (_theme_head.html), before any stylesheet, so data-theme is
 * on <html> before the first paint and a dark page never flashes light.
 * It is an external file rather than an inline script so a future
 * `script-src 'self'` CSP needs no nonce or hash for it.
 *
 * The choice lives in localStorage. "system" (or nothing stored) follows
 * prefers-color-scheme, live, so flipping the OS theme flips the page.
 * Toggles are any [data-theme-choice] buttons (_theme_toggle.html), and
 * one document-level listener drives all of them, so the script works on
 * the pages that load no other JS (login, error pages).
 */

import { install } from './theme-core'

install(window)
