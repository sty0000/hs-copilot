import { describe, expect, it } from 'vitest'
import fs from 'node:fs'
import path from 'node:path'
import runtimePaths from '../electron/runtime-paths.cjs'

const { getPythonExecutable, getRuntimeDirectories } = runtimePaths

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
