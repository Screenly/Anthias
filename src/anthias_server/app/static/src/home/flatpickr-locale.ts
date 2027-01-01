// Flatpickr's own month/weekday names for the interface languages that
// have them, so the schedule date pickers follow Settings → Language.

import { German } from 'flatpickr/dist/l10n/de'
import { Esperanto } from 'flatpickr/dist/l10n/eo'
import { Spanish } from 'flatpickr/dist/l10n/es'
import { French } from 'flatpickr/dist/l10n/fr'
import { Portuguese } from 'flatpickr/dist/l10n/pt'
import type { CustomLocale } from 'flatpickr/dist/types/locale'

import { currentLanguage } from '../i18n'

// English is Flatpickr's built-in default, so it needs no entry;
// another language is one import and one line here.
export const FLATPICKR_LOCALES: Record<string, CustomLocale> = {
  de: German,
  eo: Esperanto,
  es: Spanish,
  fr: French,
  // Flatpickr has one Portuguese locale; `pt-br` reaches it through
  // the base-language fallback below.
  pt: Portuguese,
}

// The Flatpickr locale for the active language, or undefined (English).
// A region tag (`de-DE`) falls back to its base language.
export function flatpickrLocale(): CustomLocale | undefined {
  const lang = currentLanguage().toLowerCase()
  return FLATPICKR_LOCALES[lang] ?? FLATPICKR_LOCALES[lang.split('-')[0]]
}
