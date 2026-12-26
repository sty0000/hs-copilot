import { describe, expect, it } from 'vitest'
import runtime from '../electron/runtime-paths.cjs'

const { overlayBounds, ignoreOverlayMouse, canSendAnalysis } = runtime

describe('overlay placement in logical display units', () => {
  it.each([1, 1.25, 1.5, 2])('keeps the overlay inside the work area at %sx', scale => {
    const area = { x: -Math.floor(1920 / scale), y: 12, width: Math.floor(1920 / scale),
      height: Math.floor(1080 / scale) - 48 }
    const placed = overlayBounds(area)
    expect(placed).toEqual({ x: -420, y: 12, width: 420, height: Math.min(720, area.height) })
  })

  it('clamps after monitor removal and regains the normal size on a larger display', () => {
    const small = { x: 48, y: 0, width: 352, height: 550 }
    const moved = overlayBounds(small, { x: -950, y: 940 })
    expect(moved).toEqual(small)
    expect(overlayBounds({ x: 0, y: -1080, width: 1280, height: 1040 }, moved))
      .toEqual({ x: 48, y: -760, width: 420, height: 720 })
  })
})

it('manual passthrough persists across pointer transitions until unlocked', () => {
  for (const hovering of [true, false, true]) expect(ignoreOverlayMouse(true, hovering)).toBe(true)
  expect(ignoreOverlayMouse(false, true)).toBe(false)
  expect(ignoreOverlayMouse(false, false)).toBe(true)
})

it('analysis requires a visible, ready, current overlay even after registration', () => {
  const url = 'file:///dist/index.html#/overlay'
  const webContents = { isDestroyed: () => false, isLoadingMainFrame: () => false, getURL: () => url }
  const overlay = { isVisible: () => true, isMinimized: () => false, isDestroyed: () => false, webContents }
  expect(canSendAnalysis(overlay, true, url)).toBe(true)
  for (const flag of [false, undefined, 'true']) expect(canSendAnalysis(overlay, flag, url)).toBe(false)
  for (const change of [{ isVisible: () => false }, { isMinimized: () => true }, { isDestroyed: () => true },
    { webContents: { ...webContents, isLoadingMainFrame: () => true } },
    { webContents: { ...webContents, getURL: () => 'file:///dist/index.html#/dashboard' } },
  ]) expect(canSendAnalysis({ ...overlay, ...change }, true, url)).toBe(false)
  expect(canSendAnalysis(undefined, true, url)).toBe(false)
})
