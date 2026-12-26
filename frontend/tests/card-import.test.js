import { afterEach, expect, it, vi } from 'vitest'
import { importCardFile } from '../src/CardImport'

afterEach(() => vi.unstubAllGlobals())

it('uses only the desktop bridge when loaded from a packaged page', async () => {
  const send = vi.fn()
  const importCards = vi.fn(async () => ({ ok: true, result: { imported: 1 } }))
  vi.stubGlobal('window', { hsCopilot: { importCards } })
  vi.stubGlobal('fetch', send)
  expect(await importCardFile('', { text: async () => '[{}]' }, 'x')).toBe(1)
  expect(importCards).toHaveBeenCalledWith('{"cards":[{}],"patch":"x"}')
  expect(send).not.toHaveBeenCalled()
})

it('sends the selected array without a file name or path', async () => {
  const cards = [{ id: 'A', name: 'A', dbfId: 1 }]
  const send = vi.fn(async () => ({ ok: true, json: async () => ({ imported: 1 }) }))
  vi.stubGlobal('fetch', send)
  const file = { name: 'private.json', text: async () => JSON.stringify(cards) }
  expect(await importCardFile('http://127.0.0.1:8765', file, ' demo ')).toBe(1)
  const [url, options] = send.mock.calls[0]
  expect(url).toBe('http://127.0.0.1:8765/api/knowledge/cards/import')
  expect(options.headers['X-Card-Import']).toBe('local')
  expect(JSON.parse(options.body)).toEqual({ cards, patch: 'demo' })
})

it('rejects invalid files locally and shows server errors', async () => {
  const send = vi.fn(async () => ({ ok: false, json: async () => ({ detail: '重复' }) }))
  vi.stubGlobal('fetch', send)
  await expect(importCardFile('', { text: async () => '[]' }, '')).rejects.toThrow('非空')
  expect(send).not.toHaveBeenCalled()
  await expect(importCardFile('', { text: async () => '[{}]' }, '')).rejects.toThrow('重复')
})
