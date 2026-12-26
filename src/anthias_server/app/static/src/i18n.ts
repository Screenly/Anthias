// Translation helpers for the TypeScript bundles.
//
// Strings live in Django's `djangojs` gettext domain. `base.html` loads
// the catalog for the active language from /jsi18n/ (Django's
// JavaScriptCatalog) before any bundle, which defines `window.django`.
// These wrappers read from it, and fall back to the English source
// text when it is absent (bun test, a page that skips the catalog), so
// nothing ever renders blank.
//
// `makemessages -d djangojs` finds strings by the call names below
// (gettext, ngettext, pgettext, npgettext), so keep calling them by
// these names. Pass a string literal, never a variable or a template
// literal: xgettext can only extract what it can read. Put values in
// with `interpolate()` and %(name)s placeholders, which translators can
// move around a sentence:
//
//   interpolate(gettext('Uploaded %(name)s'), { name: file.name })
//
// See "Translations" in website/content/docs/developer-documentation.md.

interface DjangoCatalog {
  gettext(msgid: string): string
  ngettext(singular: string, plural: string, count: number): string
  pgettext(context: string, msgid: string): string
  npgettext(
    context: string,
    singular: string,
    plural: string,
    count: number,
  ): string
}

declare global {
  interface Window {
    django?: Partial<DjangoCatalog>
  }
}

function catalog(): Partial<DjangoCatalog> | undefined {
  return typeof window === 'undefined' ? undefined : window.django
}

export function gettext(msgid: string): string {
  return catalog()?.gettext?.(msgid) ?? msgid
}

export function ngettext(
  singular: string,
  plural: string,
  count: number,
): string {
  const translated = catalog()?.ngettext?.(singular, plural, count)
  return translated ?? (count === 1 ? singular : plural)
}

export function pgettext(context: string, msgid: string): string {
  return catalog()?.pgettext?.(context, msgid) ?? msgid
}

export function npgettext(
  context: string,
  singular: string,
  plural: string,
  count: number,
): string {
  const translated = catalog()?.npgettext?.(context, singular, plural, count)
  return translated ?? (count === 1 ? singular : plural)
}

// Fill %(name)s placeholders from `values`. Unknown names are left in
// place so a typo shows up on screen instead of vanishing. (No
// Object.hasOwn: the Qt 5 webview's Chromium predates it.)
export function interpolate(
  format: string,
  values: Record<string, string | number>,
): string {
  return format.replace(/%\((\w+)\)s/g, (match, name: string) =>
    // Not Object.hasOwn: the Qt 5 webview (Chromium 87) lacks it.
    Object.prototype.hasOwnProperty.call(values, name) // NOSONAR
      ? String(values[name])
      : match,
  )
}

// The active interface language as a BCP 47 tag (`en`, `eo`), from the
// `lang` attribute Django renders on <html>. For Intl and date pickers.
export function currentLanguage(): string {
  if (typeof document === 'undefined') return 'en'
  return document.documentElement.lang || 'en'
}
