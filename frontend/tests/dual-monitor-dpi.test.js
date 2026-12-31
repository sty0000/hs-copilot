import fs from 'node:fs'
import path from 'node:path'
import vm from 'node:vm'
import { describe, expect, it, vi } from 'vitest'
import runtime from '../electron/runtime-paths.cjs'
import prefsMod from '../electron/overlay-preferences.cjs'

const { overlayBounds } = runtime
const { overlayPlacement, watchOverlayMoves } = prefsMod

const basePrefs = { scale: 100, font: 12, opacity: 100, locked: false, position: null }

function selectDisplay(displays, rect) {
  let best = displays[0]
  let bestArea = -1
  for (const d of displays) {
    const wa = d.workArea
    const ix = Math.max(0, Math.min(rect.x + rect.width, wa.x + wa.width) - Math.max(rect.x, wa.x))
    const iy = Math.max(0, Math.min(rect.y + rect.height, wa.y + wa.height) - Math.max(rect.y, wa.y))
    const area = ix * iy
    if (area > bestArea) {
      bestArea = area
      best = d
    }
  }
  return best
}

describe('multi-DPI and dual-monitor 420<->680 placement matrix', () => {
  it.each([
    [100, 1920, 1040],
    [125, 1536, 824],
    [150, 1280, 680],
    [175, 1097, 577],
    [200, 960, 500],
  ])('keeps single (420) and dual (680) bounds strictly inside workArea at %s%% OS DPI', (_dpi, width, height) => {
    const area = { x: 0, y: 0, width, height }
    for (const appScale of [80, 90, 100, 110, 125]) {
      for (const baseWidth of [420, 680]) {
        const { bounds, zoom } = overlayPlacement(area, { ...basePrefs, scale: appScale }, baseWidth)
        expect(zoom).toBeGreaterThan(0)
        expect(bounds.x).toBeGreaterThanOrEqual(area.x)
        expect(bounds.y).toBeGreaterThanOrEqual(area.y)
        expect(bounds.x + bounds.width).toBeLessThanOrEqual(area.x + area.width)
        expect(bounds.y + bounds.height).toBeLessThanOrEqual(area.y + area.height)
        expect(bounds.width).toBeGreaterThan(0)
        expect(bounds.height).toBeGreaterThan(0)
      }
    }
  })

  it('keeps 420->680 dual-rail expansion on negative-coordinate left monitor without spilling to primary', () => {
    const leftArea = { x: -1536, y: 0, width: 1536, height: 824 } // 1920x1080 @ 125% to the left of primary
    const savedRightEdgeOfLeft = { x: -420, y: 40 }
    const single = overlayPlacement(leftArea, { ...basePrefs, position: savedRightEdgeOfLeft }, 420)
    const dual = overlayPlacement(leftArea, { ...basePrefs, position: savedRightEdgeOfLeft }, 680)
    expect(single.bounds).toEqual({ x: -420, y: 40, width: 420, height: 720 })
    expect(dual.bounds).toEqual({ x: -680, y: 40, width: 680, height: 720 })
    expect(dual.bounds.x).toBeGreaterThanOrEqual(leftArea.x)
    expect(dual.bounds.x + dual.bounds.width).toBeLessThanOrEqual(0)
  })

  it('anchors monitor selection on 420px width so right-edge expansion never jumps to adjacent right monitor', () => {
    const left = { id: 'left', workArea: { x: 0, y: 0, width: 1920, height: 1040 } }
    const right = { id: 'right', workArea: { x: 1920, y: 0, width: 1707, height: 920 } } // 2560x1440 @ 150%
    const displays = [left, right]
    const saved = { x: 1500, y: 60 } // docked near right edge of left display at scale=125
    const scale = 125
    // Anchor rect uses 420 (as in main.cjs placement()), NOT 680:
    const anchorDisplay = selectDisplay(displays, {
      ...saved,
      width: Math.round(420 * scale / 100),
      height: Math.round(720 * scale / 100),
    })
    expect(anchorDisplay.id).toBe('left')
    const dual = overlayPlacement(anchorDisplay.workArea, { ...basePrefs, scale, position: saved }, 680)
    expect(dual.bounds.x + dual.bounds.width).toBeLessThanOrEqual(left.workArea.width)
    expect(dual.bounds.x).toBeGreaterThanOrEqual(left.workArea.x)
  })

  it('handles vertically stacked monitors (negative y) and ultra-narrow high-DPI laptop screens cleanly', () => {
    const topMonitor = { x: 0, y: -1080, width: 1920, height: 1040 }
    const dualTop = overlayPlacement(topMonitor, { ...basePrefs, position: { x: 1400, y: -900 } }, 680)
    expect(dualTop.bounds.x).toBe(1240)
    expect(dualTop.bounds.y).toBe(-900)
    expect(dualTop.bounds.y + dualTop.bounds.height).toBeLessThanOrEqual(topMonitor.y + topMonitor.height)

    // 1280x720 @ 175% -> logical ~731x371 workArea
    const tinyLaptop = { x: 0, y: 0, width: 731, height: 371 }
    const dualTiny = overlayPlacement(tinyLaptop, { ...basePrefs, scale: 125 }, 680)
    expect(dualTiny.bounds.width).toBeLessThanOrEqual(tinyLaptop.width)
    expect(dualTiny.bounds.height).toBeLessThanOrEqual(tinyLaptop.height)
    expect(dualTiny.bounds.x).toBeGreaterThanOrEqual(0)
    expect(dualTiny.bounds.y).toBeGreaterThanOrEqual(0)

    // Narrow 520px work area clamps 680px cleanly to 520px
    expect(overlayBounds({ x: 0, y: 0, width: 520, height: 700 }, null, 1, 680)).toEqual({
      x: 0, y: 0, width: 520, height: 700,
    })
  })

  it('watchOverlayMoves persists user drag across monitors (negative coords) but ignores programmatic clamps', () => {
    const listeners = new Map()
    let bounds = { x: -420, y: 50, width: 420, height: 720 }
    const win = {
      on: (ev, fn) => listeners.set(ev, fn),
      isDestroyed: () => false,
      isMinimized: () => false,
      isVisible: () => true,
      getBounds: () => bounds,
    }
    const saved = []
    watchOverlayMoves(win, pos => saved.push(pos))

    // Programmatic clamp emits moved without will-move -> must NOT save
    bounds = { x: -680, y: 50, width: 680, height: 720 }
    listeners.get('moved')()
    expect(saved).toEqual([])

    // User drag emits will-move then moved -> saves cross-screen negative position
    listeners.get('will-move')()
    bounds = { x: -1200, y: 80, width: 420, height: 720 }
    listeners.get('moved')()
    expect(saved).toEqual([{ x: -1200, y: 80 }])

    // Hide cancels pending drag
    listeners.get('will-move')()
    listeners.get('hide')()
    bounds = { x: 100, y: 100, width: 420, height: 720 }
    listeners.get('moved')()
    expect(saved).toEqual([{ x: -1200, y: 80 }])
  })
})

describe('Electron main.cjs dual-rail IPC guard, monitor anchoring, and reset behavior', () => {
  it('anchors getDisplayMatching on 420px, rejects non-overlay set-overlay-wide, and resets wideOverlay on close', async () => {
    const mainFile = path.resolve(__dirname, '../electron/main.cjs')
    const source = fs.readFileSync(mainFile, 'utf8')
    const ipcListeners = new Map()
    const matchingCalls = []
    const created = []
    const leftDisplay = { workArea: { x: 0, y: 0, width: 1920, height: 1040 } }
    const rightDisplay = { workArea: { x: 1920, y: 0, width: 1707, height: 920 } }

    class FakeWindow {
      constructor(opts) {
        this._bounds = { x: opts.x ?? 0, y: opts.y ?? 0, width: opts.width ?? 420, height: opts.height ?? 720 }
        this._events = new Map()
        this._wcEvents = new Map()
        this._visible = Boolean(opts.show)
        this._destroyed = false
        this.webContents = {
          mainFrame: { url: '' },
          isDestroyed: () => this._destroyed,
          isLoadingMainFrame: () => false,
          getURL: () => this.webContents.mainFrame.url,
          on: (ev, fn) => {
            if (!this._wcEvents.has(ev)) this._wcEvents.set(ev, [])
            this._wcEvents.get(ev).push(fn)
          },
          setZoomFactor: vi.fn(),
          send: vi.fn(),
        }
        created.push(this)
      }
      loadURL(u) { this.webContents.mainFrame.url = u; return Promise.resolve() }
      on(ev, fn) {
        if (!this._events.has(ev)) this._events.set(ev, [])
        this._events.get(ev).push(fn)
      }
      emit(ev, ...args) { for (const fn of this._events.get(ev) ?? []) fn(...args) }
      getBounds() { return { ...this._bounds } }
      setBounds(b) { this._bounds = { ...b } }
      setOpacity() {}
      setIgnoreMouseEvents() {}
      isDestroyed() { return this._destroyed }
      isMinimized() { return false }
      isVisible() { return this._visible }
      showInactive() { this._visible = true; this.emit('show') }
      hide() { this._visible = false; this.emit('hide') }
      close() { this._destroyed = true; this.emit('closed') }
    }

    const electronMock = {
      app: {
        isPackaged: false,
        getAppPath: () => path.resolve(__dirname, '..'),
        getPath: () => path.resolve(__dirname, '../..'),
        whenReady: () => Promise.resolve(),
        on: () => {},
        quit: vi.fn(),
      },
      BrowserWindow: FakeWindow,
      dialog: { showErrorBox: vi.fn() },
      globalShortcut: { register: vi.fn(() => true), unregister: vi.fn(), unregisterAll: vi.fn() },
      ipcMain: {
        on: (ch, fn) => ipcListeners.set(ch, fn),
        handle: () => {},
        removeAllListeners: () => {},
      },
      screen: {
        on: () => {},
        getPrimaryDisplay: () => leftDisplay,
        getDisplayMatching: rect => {
          matchingCalls.push(rect)
          return selectDisplay([leftDisplay, rightDisplay], rect)
        },
      },
    }

    const fakeChild = { pid: 99999, exitCode: null, killed: false, on: () => {}, kill: vi.fn() }
    const stubFs = {
      existsSync: () => false,
      mkdirSync: () => {},
      openSync: () => 3,
      closeSync: () => {},
      appendFileSync: () => {},
      statSync: () => ({ size: 0 }),
      renameSync: () => {},
      unlinkSync: () => {},
    }
    const ctx = vm.createContext({
      require: id => {
        if (id === 'electron') return electronMock
        if (id === 'fs' || id === 'node:fs') return stubFs
        if (id === 'child_process') return { spawn: () => fakeChild }
        if (id === './runtime-paths.cjs') return runtime
        if (id === './overlay-preferences.cjs') {
          return {
            ...prefsMod,
            readPreferences: () => ({ scale: 125, font: 12, opacity: 100, locked: false, position: { x: 1500, y: 60 } }),
            writePreferences: () => true,
          }
        }
        return require(id)
      },
      __dirname: path.dirname(mainFile),
      __filename: mainFile,
      process: { ...process, argv: ['electron', 'main.cjs'], env: {} },
      console,
      Buffer,
      setTimeout,
      clearTimeout,
      URL,
    })
    vm.runInContext(source, ctx)
    await new Promise(r => setTimeout(r, 20))

    // Trigger toggle-overlay to create overlay window
    ipcListeners.get('toggle-overlay')()
    const overlay = created[1]
    expect(overlay).toBeDefined()
    const initialBounds = overlay.getBounds()
    expect(initialBounds.width).toBe(Math.round(420 * 1.25))

    // Non-overlay sender must be ignored
    const dashboard = created[0]
    ipcListeners.get('set-overlay-wide')({
      sender: dashboard.webContents,
      senderFrame: dashboard.webContents.mainFrame,
    }, true)
    expect(overlay.getBounds().width).toBe(initialBounds.width)

    // Genuine overlay sender expands to 680 * 1.25 = 850, anchored on 420 so it stays on leftDisplay!
    matchingCalls.length = 0
    ipcListeners.get('set-overlay-wide')({
      sender: overlay.webContents,
      senderFrame: overlay.webContents.mainFrame,
    }, true)
    expect(matchingCalls.at(-1)?.width).toBe(Math.round(420 * 1.25))
    const wideBounds = overlay.getBounds()
    expect(wideBounds.width).toBe(Math.round(680 * 1.25))
    expect(wideBounds.x + wideBounds.width).toBeLessThanOrEqual(leftDisplay.workArea.width)

    // Closing overlay resets wideOverlay to false so next creation opens at 420 * 1.25
    overlay.close()
    ipcListeners.get('toggle-overlay')()
    const recreated = created[2]
    expect(recreated.getBounds().width).toBe(Math.round(420 * 1.25))
  })
})
