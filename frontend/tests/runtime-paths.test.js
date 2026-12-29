import { afterEach, describe, expect, it, vi } from 'vitest'
import fs from 'node:fs'
import path from 'node:path'
import runtimePaths from '../electron/runtime-paths.cjs'

const { getPythonExecutable, getRuntimeDirectories } = runtimePaths

describe('tracker-only startup', () => {
  afterEach(() => { vi.unstubAllGlobals(); vi.useRealTimers() })

  it('uses a fresh ID only for an explicit launch and ignores inherited overrides', () => {
    const inherited = { KEEP: 'yes', HS_COPILOT_TRACKER_SESSION: 'old', hs_copilot_tracker_session: 'other' }
    expect(runtimePaths.launchEnvironment(inherited, ['app', '--tracker-only=false'])).toEqual({ KEEP: 'yes' })
    const start = () => runtimePaths.launchEnvironment(inherited, ['app', '--tracker-only'])
    const env = start()
    expect(env).toEqual({ KEEP: 'yes', HS_COPILOT_TRACKER_SESSION: expect.stringMatching(/^[a-f0-9]{32}$/) })
    expect(start().HS_COPILOT_TRACKER_SESSION).not.toBe(env.HS_COPILOT_TRACKER_SESSION)
    expect(inherited.HS_COPILOT_TRACKER_SESSION).toBe('old')
  })

  it('keeps a tracker launch on one service without changing regular startup', () => {
    const env = { Web_Concurrency: '2', UVICORN_WORKERS: '3', uvicorn_reload: '1', HS_LOGS_DIR: 'logs' }
    expect(runtimePaths.launchEnvironment(env, ['app'])).toEqual(env)
    expect(runtimePaths.launchEnvironment(env, ['app', '--tracker-only'])).toEqual({
      HS_LOGS_DIR: 'logs', HS_COPILOT_TRACKER_SESSION: expect.any(String),
    })
  })

  const mode = { service_id: 'new', tracker_only: true, mode_epoch: 0 }
  const response = patch => ({ ok: true, json: async () => ({ ...mode, ...patch }) })

  it('only reads the local startup mode and retries while the child is starting', async () => {
    vi.useFakeTimers()
    const read = vi.fn().mockRejectedValueOnce(new Error()).mockResolvedValue(response({}))
    vi.stubGlobal('fetch', read)
    const ready = runtimePaths.waitForTracker('new', () => true)
    await vi.advanceTimersByTimeAsync(1000)
    expect(await ready).toBe(true)
    expect(read).toHaveBeenCalledTimes(2)
    for (const [url, options] of read.mock.calls) {
      expect(url).toBe('http://127.0.0.1:8765/api/tracker/mode')
      expect(options.redirect).toBe('error')
      expect(options.method ?? 'GET').toBe('GET')
      expect(options.body).toBeUndefined()
    }
  })

  it.each([{ service_id: 'old' }, { tracker_only: false }, { tracker_only: 'true' }, { mode_epoch: 1 }])(
    'rejects a different service or a mode switch before startup: %o', async patch => {
      const read = vi.fn().mockResolvedValue(response(patch))
      vi.stubGlobal('fetch', read)
      expect(await runtimePaths.waitForTracker('new', () => true)).toBe(false)
      expect(read).toHaveBeenCalledOnce()
    })

  it('does not accept an exited child or an indefinitely unavailable service', async () => {
    vi.useFakeTimers()
    let running = true
    const read = vi.fn(async () => { running = false; return response({}) })
    vi.stubGlobal('fetch', read)
    expect(await runtimePaths.waitForTracker('new', () => running)).toBe(false)
    expect(await runtimePaths.waitForTracker('new', () => false)).toBe(false)
    expect(read).toHaveBeenCalledOnce()
    read.mockRejectedValue(new Error())
    const timed = runtimePaths.waitForTracker('new', () => true)
    await vi.advanceTimersByTimeAsync(32000)
    expect(await timed).toBe(false)
  })
})

describe('Electron runtime directories', () => {
  it.each(['HS_COPILOT_DATA_DIR', 'HS_COPILOT_LOG_DIR'])('rejects %s inside the game logs', key => {
    for (const dest of [path.resolve('game'), path.resolve('game/subdir')]) {
      expect(() => getRuntimeDirectories({ projectRoot: path.resolve('dev'),
        env: { HS_LOGS_DIR: path.resolve('game'), [key]: dest } })).toThrow('HS_LOGS_DIR')
    }
  })

  it('ignores HS_DEV in a packaged app even for non-ASCII paths with fragments', () => {
    const options = { dev: '1', appPath: path.resolve('用户 #1/app.asar') }
    const url = runtimePaths.rendererUrl({ ...options, isPackaged: true }, 'dashboard')
    expect(url).toMatch(/^file:.*%20%231\/app\.asar\/dist\/index\.html#\/dashboard$/)
    expect(runtimePaths.rendererUrl({ ...options, isPackaged: false }, 'dashboard'))
      .toBe('http://127.0.0.1:5173/#/dashboard')
  })

  it('resolves the bundled embeddable Python for packaged builds', () => {
    expect(getPythonExecutable({ isPackaged: true, resourceRoot: 'C:/package/resources' }))
      .toBe(path.join('C:/package/resources', 'python', 'python.exe'))
  })

  it('keeps the project virtual environment for development builds', () => {
    expect(getPythonExecutable({ isPackaged: false, resourceRoot: 'C:/project' }))
      .toBe(path.join('C:/project', '.venv', 'Scripts', 'python.exe'))
  })

  it('uses persistent userData directories for packaged builds', () => {
    const directories = getRuntimeDirectories({
      isPackaged: true,
      env: { HS_COPILOT_LOG_DIR: path.resolve('other-logs'), HS_COPILOT_DATA_DIR: path.resolve('other-data') },
      userDataPath: 'C:/Users/test/AppData/Roaming/HS Copilot',
      projectRoot: 'C:/project',
    })
    expect(directories.logs).toBe(path.join('C:/Users/test/AppData/Roaming/HS Copilot', 'logs'))
    expect(directories.data).toBe(path.join('C:/Users/test/AppData/Roaming/HS Copilot', 'data'))
    expect(directories.preferences).toBe(directories.data)
  })

  it('keeps the selected application paths separate from read-only game logs', () => {
    const env = { HS_COPILOT_LOG_DIR: path.resolve('应用 日志'), HS_COPILOT_DATA_DIR: path.resolve('数据'), HS_LOGS_DIR: path.resolve('游戏') }
    const options = { isPackaged: false, projectRoot: path.resolve('dev') }
    expect(getRuntimeDirectories({ ...options, env })).toEqual({
      logs: env.HS_COPILOT_LOG_DIR, data: env.HS_COPILOT_DATA_DIR, preferences: env.HS_COPILOT_DATA_DIR,
    })
    expect(() => getRuntimeDirectories({ ...options, env: {
      HS_LOGS_DIR: path.join(options.projectRoot, 'runtime'), HS_COPILOT_LOG_DIR: env.HS_COPILOT_LOG_DIR,
    } })).toThrow('HS_LOGS_DIR')
    expect(getRuntimeDirectories({ ...options, env: { HS_LOGS_DIR: env.HS_LOGS_DIR } }).logs)
      .toBe(path.join(options.projectRoot, 'runtime', 'logs'))
  })

  it.each(['HS_COPILOT_LOG_DIR', 'HS_COPILOT_DATA_DIR'])('rejects relative %s instead of using the development default', key => {
    expect(() => getRuntimeDirectories({ projectRoot: path.resolve('dev'), env: { [key]: './relative' } })).toThrow(key)
  })

  it('keeps development logs and database in the project runtime/data directories', () => {
    const directories = getRuntimeDirectories({
      isPackaged: false,
      userDataPath: 'C:/Users/test/AppData/Roaming/HS Copilot',
      projectRoot: 'C:/project',
    })
    expect(directories.logs).toBe(path.join('C:/project', 'runtime', 'logs'))
    expect(directories.data).toBe(path.join('C:/project', 'backend', 'data'))
    expect(directories.preferences).toBe(path.join('C:/project', 'runtime'))
  })

  it('ships a valid multi-size ICO application icon', () => {
    const iconPath = path.resolve(import.meta.dirname, '..', 'build', 'icon.ico')
    const icon = fs.readFileSync(iconPath)
    expect(fs.existsSync(iconPath)).toBe(true)
    expect(icon.subarray(0, 4)).toEqual(Buffer.from([0x00, 0x00, 0x01, 0x00]))

    const count = icon.readUInt16LE(4)
    expect(count).toBe(6)
    const sizes = new Set()
    for (let index = 0; index < count; index += 1) {
      const entry = 6 + index * 16
      const width = icon[entry] || 256
      const height = icon[entry + 1] || 256
      const byteLength = icon.readUInt32LE(entry + 8)
      const offset = icon.readUInt32LE(entry + 12)
      expect(width).toBe(height)
      expect(offset).toBeGreaterThanOrEqual(6 + count * 16)
      expect(offset + byteLength).toBeLessThanOrEqual(icon.length)
      sizes.add(width)
    }
    expect([...sizes].sort((left, right) => left - right)).toEqual([16, 32, 48, 64, 128, 256])
  })
})
