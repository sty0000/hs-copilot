import { createRequire } from 'node:module'
import { EventEmitter } from 'node:events'
import path from 'node:path'
import { afterEach, describe, expect, it, vi } from 'vitest'
import preferences from '../electron/overlay-preferences.cjs'

const fs = createRequire(import.meta.url)('node:fs')
const { readPreferences, writePreferences, updatePreferences, overlayPlacement } = preferences
const defaults = { scale: 100, font: 12, opacity: 100, locked: false, position: null }
const saved = { scale: 125, font: 14, opacity: 70, locked: true, position: { x: -744, y: 81 } }

it('only accepts discrete display controls and restores position and interaction on reset', () => {
  const patch = { scale: 90, font: 13, opacity: 80, locked: false }
  expect(updatePreferences(saved, patch)).toEqual({ ...patch, position: saved.position })
  expect(updatePreferences(saved, { locked: false })).toEqual({ ...saved, locked: false })
  expect(updatePreferences(saved, 'reset')).toEqual(defaults)
  for (const bad of [null, [], {}, 'true', { locked: 1 }, { scale: '100' }, { scale: NaN }, { font: 15 },
    { opacity: 0 }, { locked: true, other: 3 }, { position: null }, { position: saved.position },
    JSON.parse('{"__proto__": {}}')]) expect(updatePreferences(saved, bad)).toBeNull()
})

it('scales the logical frame, clamps a displaced monitor and caps zoom on narrow screens', () => {
  const left = { x: -1920, y: 0, width: 1920, height: 1040 }
  expect(overlayPlacement(left, saved)).toEqual({
    bounds: { ...saved.position, width: 525, height: 900 }, zoom: 1.25,
  })
  expect(overlayPlacement(left, { ...defaults, scale: 80 })).toEqual({
    bounds: { x: -336, y: 0, width: 336, height: 576 }, zoom: 0.8,
  })
  const small = { x: 12, y: 0, width: 352, height: 550 }
  expect(overlayPlacement(small, saved)).toEqual({ bounds: small, zoom: 1.1 })
  expect(overlayPlacement({ ...left, x: 0 }, saved).bounds.x).toEqual(0)
  expect(overlayPlacement(left, saved).bounds.x).toEqual(-744)
})

it('only saves a completed visible drag, never an automatic adjustment or interrupted move', () => {
  const save = vi.fn()
  const window = Object.assign(new EventEmitter(), {
    isVisible: () => true, isMinimized: () => false, isDestroyed: () => false,
    getBounds: () => ({ x: -812, y: 54, width: 420, height: 720 }),
  })
  preferences.watchOverlayMoves(window, save)
  window.emit('moved')
  for (const event of ['hide', 'minimize']) {
    window.emit('will-move')
    window.emit(event)
    window.emit('moved')
  }
  expect(save).not.toHaveBeenCalled()
  window.emit('will-move')
  window.emit('will-move')
  window.emit('moved')
  window.emit('moved')
  expect(save.mock.calls).toEqual([[{ x: -812, y: 54 }]])
})

describe('local overlay preferences', () => {
  const dir = path.resolve('virtual-settings')
  const filename = path.join(dir, 'overlay-preferences.v1.json')
  const file = { isFile: () => true, nlink: 1n, size: 100n, dev: 1n, ino: 2n }
  afterEach(() => vi.restoreAllMocks())

  function mockDisk(data, entry = file) {
    vi.spyOn(fs, 'lstatSync').mockImplementation(p => p === filename
      ? (data === undefined ? undefined : entry) : { isDirectory: () => true })
    vi.spyOn(fs, 'openSync').mockImplementation(() => { data ??= ''; return 42 })
    vi.spyOn(fs, 'fstatSync').mockReturnValue(file)
    vi.spyOn(fs, 'readFileSync').mockImplementation(() => data)
    vi.spyOn(fs, 'writeFileSync').mockImplementation((_, text) => { data = text + data.slice(text.length) })
    vi.spyOn(fs, 'ftruncateSync').mockImplementation((_, length) => { data = data.slice(0, length) })
    vi.spyOn(fs, 'closeSync').mockImplementation(() => {})
  }

  it('creates the fixed file exclusively and replaces a longer value through the checked handle', () => {
    mockDisk()
    expect(readPreferences(dir)).toEqual(defaults)
    expect(writePreferences(dir, saved)).toBe(true)
    expect(fs.openSync).toHaveBeenCalledWith(filename, 'wx', 0o600)
    expect(readPreferences(dir)).toEqual(saved)
    expect(writePreferences(dir, defaults)).toBe(true)
    expect(fs.openSync).toHaveBeenCalledWith(filename, 'r+', 0o600)
    expect(readPreferences(dir)).toEqual(defaults)
  })

  it('recovers from damaged or unexpected settings and reports failed writes', () => {
    mockDisk('{')
    expect(readPreferences(dir)).toEqual(defaults)
    for (const patch of [{ position: { x: 1 } }, { position: { x: 1.1, y: 2 } }, { path: 'extra' }, { locked: 1 }]) {
      fs.readFileSync.mockReturnValueOnce(JSON.stringify({ ...saved, ...patch }))
      expect(readPreferences(dir)).toEqual(defaults)
      expect(writePreferences(dir, { ...saved, ...patch })).toBe(false)
    }
    fs.writeFileSync.mockImplementationOnce(() => { throw new Error('disk full') })
    expect(writePreferences(dir, saved)).toBe(false)
    expect(fs.closeSync).toHaveBeenLastCalledWith(42)
  })

  it.each([{ isFile: () => false }, { nlink: 2n }, { size: 8192n }])('rejects links and oversized files', patch => {
    mockDisk(JSON.stringify(saved), { ...file, ...patch })
    expect(readPreferences(dir)).toEqual(defaults)
    expect(writePreferences(dir, defaults)).toBe(false)
    expect(fs.openSync).not.toHaveBeenCalled()
  })

  it('rejects linked directories and a file replaced between inspection and open', () => {
    mockDisk(JSON.stringify(saved))
    fs.lstatSync.mockReturnValueOnce({ isDirectory: () => false })
    expect(writePreferences(dir, defaults)).toBe(false)
    expect(fs.openSync).not.toHaveBeenCalled()
    fs.fstatSync.mockReturnValue({ ...file, ino: 3n })
    expect(readPreferences(dir)).toEqual(defaults)
    expect(writePreferences(dir, defaults)).toBe(false)
    expect(fs.writeFileSync).not.toHaveBeenCalled()
    expect(fs.readFileSync).not.toHaveBeenCalled()
  })
})
