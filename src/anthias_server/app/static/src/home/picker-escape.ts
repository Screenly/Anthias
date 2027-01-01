// With allowInput, flatpickr leaves Escape in the text field alone, so
// it reached the dialog's window-level Escape handler and closed the
// whole form (unsaved edits included) along with the calendar. The
// first Escape now closes just the calendar; the dialog handlers skip
// an Escape that was default-prevented. Bound once per input: the
// pickers are rebuilt on every open, so the live one is looked up then.
export function bindPickerEscape(input: HTMLInputElement): void {
  if (input.dataset.pickerEscape) return
  input.dataset.pickerEscape = 'bound'
  input.addEventListener('keydown', (event) => {
    if (event.key !== 'Escape') return
    const picker = (input as { _flatpickr?: { isOpen: boolean; close: () => void } })
      ._flatpickr
    if (!picker?.isOpen) return
    event.preventDefault()
    picker.close()
  })
}
