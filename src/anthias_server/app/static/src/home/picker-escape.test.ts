import { afterEach, expect, test } from 'bun:test'

import { bindPickerEscape } from './picker-escape'

type PickerInput = HTMLInputElement & {
  _flatpickr?: { isOpen: boolean; close: () => void }
}

function setup(isOpen: boolean): { input: PickerInput; closed: () => number; dialogClosed: () => number } {
  document.body.innerHTML = '<input type="text">'
  const input = document.querySelector('input') as PickerInput
  let closes = 0
  input._flatpickr = {
    isOpen,
    close: () => {
      closes += 1
    },
  }
  // The dialog's @keydown.escape.window="$event.defaultPrevented || close()"
  let dialogCloses = 0
  const onWindow = (event: KeyboardEvent): void => {
    if (event.key === 'Escape' && !event.defaultPrevented) dialogCloses += 1
  }
  window.addEventListener('keydown', onWindow)
  cleanups.push(() => window.removeEventListener('keydown', onWindow))
  return { input, closed: () => closes, dialogClosed: () => dialogCloses }
}

const cleanups: (() => void)[] = []
afterEach(() => {
  for (const cleanup of cleanups.splice(0)) cleanup()
})

function escape(input: HTMLInputElement): void {
  input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }))
}

test('Escape with the calendar open closes only the calendar', () => {
  const { input, closed, dialogClosed } = setup(true)
  bindPickerEscape(input)
  escape(input)
  expect(closed()).toBe(1)
  expect(dialogClosed()).toBe(0)
})

test('Escape with the calendar closed reaches the dialog', () => {
  const { input, closed, dialogClosed } = setup(false)
  bindPickerEscape(input)
  escape(input)
  expect(closed()).toBe(0)
  expect(dialogClosed()).toBe(1)
})

test('binding twice (a picker rebuilt on reopen) adds one listener', () => {
  const { input, closed } = setup(true)
  bindPickerEscape(input)
  bindPickerEscape(input)
  escape(input)
  expect(closed()).toBe(1)
})

test('without the binding the dialog would close too', () => {
  const { input, closed, dialogClosed } = setup(true)
  escape(input)
  expect(closed()).toBe(0)
  expect(dialogClosed()).toBe(1)
})
