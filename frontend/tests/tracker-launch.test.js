// @vitest-environment node
import { EventEmitter } from 'node:events'
import { readFileSync } from 'node:fs'
import path from 'node:path'
import { runInNewContext } from 'node:vm'
import { expect, it, vi } from 'vitest'
import runtime from '../electron/runtime-paths.cjs'

const main = readFileSync(new URL('../electron/main.cjs', import.meta.url), 'utf8')

async function launch({ busy = false, windowFailure = false } = {}) {
  const env = { WEB_CONCURRENCY: '2', UVICORN_WORKERS: '3', UVICORN_RELOAD: 'true' }
  const child = Object.assign(new EventEmitter(), { pid: 123, exitCode: null, kill: vi.fn() })
  const spawn = vi.fn(() => child)
  const quit = vi.fn()
  const showErrorBox = vi.fn()
  const createWindow = vi.fn()
  class BrowserWindow extends EventEmitter {
    constructor() {
      super()
      createWindow()
      if (windowFailure) throw new Error('Window unavailable')
      this.webContents = new EventEmitter()
    }
    loadURL() {}
    isDestroyed() { return false }
  }
  const probe = Object.assign(new EventEmitter(), {
    listen(port, host, ready) {
      if (busy) this.emit('error', Object.assign(new Error('Port busy'), { code: 'EADDRINUSE' }))
      else ready()
    },
    close(done) { done() },
  })
  const modules = {
    path,
    electron: {
      app: Object.assign(new EventEmitter(), {
        isPackaged: true, getPath: () => 'profile', getAppPath: () => 'app',
        whenReady: async () => {}, quit,
      }),
      BrowserWindow, dialog: { showErrorBox }, screen: new EventEmitter(),
      ipcMain: Object.assign(new EventEmitter(), { handle: vi.fn() }),
      globalShortcut: { register: vi.fn() },
    },
    fs: {
      existsSync: () => true, statSync: () => ({ size: 0 }), mkdirSync() {},
      openSync: () => 42, closeSync() {},
      appendFileSync() { throw new Error('Log unavailable') },
    },
    child_process: { spawn },
    'node:net': { createServer: () => probe },
    './runtime-paths.cjs': { ...runtime, waitForTracker: async (session, running) => running() },
    './overlay-preferences.cjs': { readPreferences: () => ({}) },
  }
  runInNewContext(main, {
    require: name => modules[name], __dirname: 'electron', console: { warn: vi.fn() },
    process: { env, argv: ['app', '--tracker-only'], resourcesPath: 'resources' },
  })
  await new Promise(resolve => setImmediate(resolve))
  return { spawn, child, createWindow, showErrorBox, quit }
}

it('reports a busy tracker port and quits before starting a backend or window', async () => {
  const { spawn, createWindow, showErrorBox, quit } = await launch({ busy: true })
  expect(spawn).not.toHaveBeenCalled()
  expect(createWindow).not.toHaveBeenCalled()
  expect(showErrorBox).toHaveBeenCalled()
  expect(quit).toHaveBeenCalled()
})

it('starts one tracker worker and quits on child exit even when logging fails', async () => {
  const { spawn, child, createWindow, showErrorBox, quit } = await launch()
  expect(spawn).toHaveBeenCalledTimes(1)
  const [, args, { env }] = spawn.mock.calls[0]
  expect(args.join(' ')).toMatch(/(?:^| )--workers 1(?: |$)/)
  for (const key of ['WEB_CONCURRENCY', 'UVICORN_WORKERS', 'UVICORN_RELOAD']) {
    expect(env).not.toHaveProperty(key)
  }
  expect(createWindow).toHaveBeenCalled()
  expect(showErrorBox).not.toHaveBeenCalled()
  expect(quit).not.toHaveBeenCalled()
  child.emit('exit', 1, null)
  expect(quit).toHaveBeenCalled()
})

it('stops the child and reports startup failure when window creation and logging fail', async () => {
  const { child, createWindow, showErrorBox, quit } = await launch({ windowFailure: true })
  expect(createWindow).toHaveBeenCalled()
  expect(child.kill).toHaveBeenCalled()
  expect(showErrorBox).toHaveBeenCalled()
  expect(quit).toHaveBeenCalled()
})
