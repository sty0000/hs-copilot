import { expect, it } from 'vitest'
import { revealTrackerFocus } from '../src/TrackerPanel'

function fixture({ top = 56, keyboard = true, popup = false, columns = false } = {}) {
  const header = bottom => ({ getBoundingClientRect: () => ({ bottom }) })
  const overlay = {
    scrollTop: 680,
    querySelector: selector => selector === '.tracker-pinned' ? header(118.33) : null,
  }
  const table = {
    scrollTop: 150,
    querySelector: selector => selector === 'th' ? header(75) : null,
  }
  const target = {
    matches: selector => selector === ':focus-visible' && keyboard,
    closest: selector => ({
      '.overlay': overlay, '.card-face': popup, '.deck-scroll': columns ? table : null,
    })[selector],
    getBoundingClientRect: () => ({ top: top + (680 - overlay.scrollTop) + (150 - table.scrollTop) }),
  }
  return { overlay, table, target }
}

it('clears the pinned counts and focus outline on a fractional device scale without drifting', () => {
  const { target, overlay } = fixture()
  revealTrackerFocus(target)
  expect(target.getBoundingClientRect().top).toBe(123)
  revealTrackerFocus(target)
  expect(overlay.scrollTop).toBe(613)
})

it('measures the outer overlap after scrolling beneath column headings', () => {
  const { target, overlay, table } = fixture({ columns: true })
  revealTrackerFocus(target)
  expect(table.scrollTop).toBe(127)
  expect(overlay.scrollTop).toBe(636)
  expect(target.getBoundingClientRect().top).toBe(123)
})

it.each([{ keyboard: false }, { popup: true }, { top: 130 }])('leaves clicks, dialogs and visible rows in place %j', options => {
  const { target, overlay, table } = fixture(options)
  revealTrackerFocus(target)
  expect([overlay.scrollTop, table.scrollTop]).toEqual([680, 150])
})
