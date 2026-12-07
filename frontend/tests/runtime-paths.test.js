import { describe, expect, it } from 'vitest'
import path from 'node:path'
import runtimePaths from '../electron/runtime-paths.cjs'

const { getRuntimeDirectories } = runtimePaths

describe('Electron runtime directories', () => {
  it('uses persistent userData directories for packaged builds', () => {
    const directories = getRuntimeDirectories({
      isPackaged: true,
      userDataPath: 'C:/Users/test/AppData/Roaming/HS Copilot',
      projectRoot: 'C:/project',
    })
    expect(directories.logs).toBe(path.join('C:/Users/test/AppData/Roaming/HS Copilot', 'logs'))
    expect(directories.data).toBe(path.join('C:/Users/test/AppData/Roaming/HS Copilot', 'data'))
  })

  it('keeps development logs and database in the project runtime/data directories', () => {
    const directories = getRuntimeDirectories({
      isPackaged: false,
      userDataPath: 'C:/Users/test/AppData/Roaming/HS Copilot',
      projectRoot: 'C:/project',
    })
    expect(directories.logs).toBe(path.join('C:/project', 'runtime', 'logs'))
    expect(directories.data).toBe(path.join('C:/project', 'backend', 'data'))
  })
})
