import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, expect, it, vi } from 'vitest'
import { OverlaySettings, watchOverlayPreferences } from '../src/OverlaySettings'

const initial = { scale: 100, font: 12, opacity: 100, locked: false, saved: true, revision: 0 }
function bridge() {
  let notify
  const stop = vi.fn()
  return {
    onOverlayPreferences: vi.fn(callback => { notify = callback; return stop }),
    overlayPreferences: vi.fn().mockResolvedValue(initial),
    send: value => notify(value), stop,
  }
}
afterEach(() => vi.unstubAllGlobals())

it('only exposes the controls in a desktop window with both bridge methods', () => {
  const page = () => renderToStaticMarkup(createElement(OverlaySettings))
  expect(page()).toBe('')
  vi.stubGlobal('window', { hsCopilot: { overlayPreferences: vi.fn() } })
  expect(page()).toBe('')
  const api = bridge()
  vi.stubGlobal('window', { hsCopilot: api })
  expect(page()).toContain('悬浮窗设置')
  expect(page()).toContain('Alt+L')
  expect(api.overlayPreferences).not.toHaveBeenCalled()
})

it('keeps newer shortcuts across late reads, duplicate requests and teardown', async () => {
  const api = bridge()
  const shortcut = { ...initial, locked: true, revision: 2 }
  api.overlayPreferences.mockImplementationOnce(async () => {
    api.send(shortcut)
    return initial
  })
  let view
  const watch = watchOverlayPreferences(api, next => { view = next })
  await Promise.resolve()
  expect(view).toEqual({ prefs: shortcut, busy: false, failed: false })
  api.overlayPreferences.mockResolvedValueOnce({ ...initial, revision: 3, saved: false })
  await Promise.all([watch.request('reset'), watch.request({ opacity: 60 })])
  expect(api.overlayPreferences.mock.calls).toEqual([[undefined], ['reset']])
  expect(view.prefs).toMatchObject({ locked: false, saved: false })
  api.send(shortcut)
  expect(view.prefs.revision).toBe(3)
  watch.stop()
  expect(api.stop).toHaveBeenCalledOnce()
  api.send({ ...initial, revision: 4 })
  expect(view.prefs.revision).toBe(3)
})

it('recovers from failed reads and rejects invalid snapshots without inventing lock state', async () => {
  const api = bridge()
  api.overlayPreferences.mockRejectedValueOnce(new Error())
  let view
  const watch = watchOverlayPreferences(api, next => { view = next })
  await Promise.resolve()
  expect(view).toEqual({ prefs: undefined, busy: false, failed: true })
  await watch.request()
  expect(view).toEqual({ prefs: initial, busy: false, failed: false })
  for (const invalid of [{ opacity: 0 }, { font: 42 }, { scale: Infinity }, { locked: 1 }, { revision: 1.2 }]) {
    api.send({ ...initial, revision: 1, ...invalid })
    expect(view).toEqual({ prefs: initial, busy: false, failed: true })
  }
  api.send({ ...initial, revision: 1, font: 14 })
  expect(view.failed).toBe(false)
  api.overlayPreferences.mockRejectedValueOnce(new Error())
  await watch.request({ font: 13 })
  expect(view.failed).toBe(true)
  expect(view.prefs.font).toBe(14)
  watch.stop()
})
