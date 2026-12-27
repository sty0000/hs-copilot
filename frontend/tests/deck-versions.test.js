import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { LIBRARY_KEY, readVersions, removeVersion, saveVersion, watchVersions } from '../src/deckVersions'

const code = 'AAECAQY='
const first = { id: 1, name: '冰法', code }
let raw

beforeEach(() => {
  raw = null
  vi.stubGlobal('localStorage', {
    getItem: vi.fn(key => key === LIBRARY_KEY ? raw : null),
    setItem: vi.fn((key, data) => { if (key === LIBRARY_KEY) raw = data }),
  })
  vi.stubGlobal('navigator', { locks: { request: vi.fn(async (_, options, run) => run()) } })
})

afterEach(() => vi.unstubAllGlobals())

it('refreshes version choices on local edits, cross-window storage changes, corruption and clearing', async () => {
  vi.stubGlobal('window', new EventTarget())
  const receive = vi.fn()
  const stop = watchVersions(receive)
  const storage = key => window.dispatchEvent(Object.assign(new Event('storage'), { key }))
  try {
    expect(receive).toHaveBeenLastCalledWith([])
    await saveVersion(first.name, code)
    expect(receive).toHaveBeenLastCalledWith([first])
    await removeVersion(first)
    expect(receive).toHaveBeenLastCalledWith([])
    raw = JSON.stringify({ nextId: 2, versions: [first] })
    storage('another-key')
    expect(receive).toHaveBeenCalledTimes(3)
    storage(LIBRARY_KEY)
    expect(receive).toHaveBeenLastCalledWith([first])
    raw = '{'
    storage(LIBRARY_KEY)
    expect(receive).toHaveBeenLastCalledWith(null)
    raw = null
    storage(null)
    expect(receive).toHaveBeenLastCalledWith([])
  } finally {
    stop()
  }
  storage(LIBRARY_KEY)
  await saveVersion(first.name, code)
  expect(receive).toHaveBeenCalledTimes(6)
})

it('saves only the name, code and stable version ID, including same-name revisions', async () => {
  expect(readVersions()).toEqual([])
  expect(localStorage.setItem).not.toHaveBeenCalled()
  expect(await saveVersion(' 冰法 ', code)).toEqual([first])
  const second = { ...first, id: 2, code: 'AAECAQg=' }
  expect(await saveVersion(first.name, second.code)).toEqual([second, first])
  expect(readVersions()).toStrictEqual([second, first])
  await expect(saveVersion('另一个名字', code)).rejects.toThrow('已保存')
  expect(await removeVersion(second)).toEqual([first])
  expect(await removeVersion(first)).toEqual([])
  expect(await saveVersion(first.name, code)).toEqual([{ ...first, id: 3 }])
})

it('checks the latest stored data under the lock and removes only an exact match', async () => {
  navigator.locks.request.mockImplementationOnce(async (key, { signal }, run) => {
    expect(key).toBe(LIBRARY_KEY)
    expect(signal).toBeInstanceOf(AbortSignal)
    raw = JSON.stringify({ nextId: 2, versions: [first] })
    return run()
  })
  await expect(saveVersion('不同名称', code)).rejects.toThrow('已保存')
  for (const patch of [{ id: 2 }, { name: '旧名称' }, { code: 'AAECAQg=' }]) {
    await expect(removeVersion({ ...first, ...patch })).rejects.toThrow('已变更')
  }
  expect(localStorage.setItem).not.toHaveBeenCalled()
})

it.each([
  ['  ', code], ['中'.repeat(25), code], ['标题\n', code], ['\u202e冰法', code], ['冰\u2067法', code],
  ['冰法', '# PRIVATE\n' + code], ['冰法', code + '\n'], ['冰法', 'A'.repeat(1025)],
])('rejects unsafe names and unextracted codes, case %#', async (name, input) => {
  await expect(saveVersion(name, input)).rejects.toThrow()
  expect(localStorage.setItem).not.toHaveBeenCalled()
})

it('never evicts an old deck when full', async () => {
  for (let i = 0; i < 60; i++) await saveVersion('套牌', 'AA' + String(i).padStart(2, '0'))
  const full = raw
  await expect(saveVersion(first.name, code)).rejects.toThrow('60')
  expect(raw).toBe(full)
})

it.each([
  '{', 'null', '{}', ' '.repeat(100001),
  ...[[first, first], [null], [{ ...first, id: 3 }], [{ ...first, code: '# PRIVATE' }],
    [{ ...first, name: '\n名称' }], [{ ...first, notes: 'PRIVATE' }],
    [{ ...first, id: 2 }, first]].map(versions => JSON.stringify({ nextId: 3, versions })),
])('refuses to overwrite a malformed library, case %#', async invalid => {
  raw = invalid
  expect(() => readVersions()).toThrow('记录异常')
  await expect(saveVersion(first.name, code)).rejects.toThrow('记录异常')
  await expect(removeVersion(first)).rejects.toThrow('记录异常')
  expect(localStorage.setItem).not.toHaveBeenCalled()
})

it('handles missing locks, read denial and quota failure without reporting a successful edit', async () => {
  const fail = () => { throw new Error('PRIVATE') }
  localStorage.getItem.mockImplementationOnce(fail)
  await expect(saveVersion(first.name, code)).rejects.toThrow('读取')
  localStorage.setItem.mockImplementationOnce(fail)
  await expect(saveVersion(first.name, code)).rejects.toThrow('写入失败')
  vi.stubGlobal('navigator', {})
  await expect(saveVersion(first.name, code)).rejects.toThrow('锁定')
  expect(readVersions()).toEqual([])
})
