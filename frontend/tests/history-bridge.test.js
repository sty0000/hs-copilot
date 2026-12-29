import { readFileSync } from 'node:fs'
import { runInNewContext } from 'node:vm'
import { expect, it, vi } from 'vitest'

// Register the real IPC handlers without starting Electron, its backend or any network requests.
function bridge() {
  const handlers = new Map()
  const sender = { mainFrame: { url: 'dashboard' } }
  const event = { sender, senderFrame: sender.mainFrame }
  const fetch = vi.fn(async () => ({ ok: true, json: async () => ({ enabled: true }) }))
  const electron = {
    app: { whenReady: () => new Promise(() => {}), on() {}, getAppPath: () => '' },
    ipcMain: { handle: (name, handler) => handlers.set(name, handler), on() {} },
    ipcRenderer: { invoke: async (name, ...args) => handlers.get(name)(event, ...args) },
    contextBridge: { exposeInMainWorld: (_, api) => { electron.api = api } },
  }
  const require = name => name === 'electron' ? electron : { rendererUrl: (_, route) => route }
  const source = name => readFileSync(new URL('../electron/' + name + '.cjs', import.meta.url), 'utf8')
  runInNewContext(source('main') + '\ndashboard = fakeDashboard', {
    require, fetch, AbortSignal, process: { env: {} },
    fakeDashboard: { webContents: sender, isDestroyed: () => false },
  })
  runInNewContext(source('preload'), { require })
  return { api: electron.api, fetch, event }
}

it('keeps read-only history and allows a single detail toggle with enabled=true', async () => {
  const { api, fetch } = bridge()
  await api.localHistory()
  expect(fetch.mock.calls[0][1]).not.toHaveProperty('body')
  await api.localHistory(true, undefined, undefined, false)
  expect(JSON.parse(fetch.mock.calls[1][1].body)).toEqual({ enabled: true, times: false })
  for (const args of [
    [false, undefined, undefined, true], [undefined, undefined, undefined, false],
    [true, undefined, undefined, 1], [true, false, undefined, true], [true, undefined, true, false],
  ]) {
    await expect(api.localHistory(...args)).rejects.toThrow('Invalid history request')
  }
  expect(fetch).toHaveBeenCalledTimes(2)
})

it('posts only selected filters and accepts an inclusive single leap day', async () => {
  const { api, fetch } = bridge()
  for (const filters of [{}, { period: 'unknown' }, {
    deckstring: 'AAECAQY=', since: '2024-02-29', until: '2024-02-29',
    period: 'evening', own: 'DEATHKNIGHT', opponent: 'unknown', first: 'second',
  }]) {
    await expect(api.filteredHistory(filters)).resolves.toEqual({ enabled: true })
    expect(fetch).toHaveBeenLastCalledWith('http://127.0.0.1:8765/api/tracker/history/filter',
      expect.objectContaining({ method: 'POST', body: JSON.stringify(filters), cache: 'no-store', redirect: 'error' }))
  }
})

it('rejects invalid filters before fetching', async () => {
  const { api, fetch } = bridge()
  for (const filters of [
    null, undefined, [], 1, 'all', new Date(), new Map(), { extra: 'x' }, { own: 'mage' },
    { opponent: 'NEUTRAL' }, { first: true }, { first: 'both' }, { period: 'day' },
    { deckstring: 'bad' }, { deckstring: 'A'.repeat(1025) }, { since: '2026-02-29' },
    { until: '0000-01-01' }, { since: '2026-1-01' }, { since: '2025-01-01', until: '2024-12-31' },
    { period: 'unknown', since: '2024-01-01' }, { period: 'unknown', until: '2024-01-01' },
  ]) await expect(api.filteredHistory(filters)).rejects.toThrow('Invalid history filters')
  expect(fetch).not.toHaveBeenCalled()
})

it('blocks non-dashboard frames and discards responses after navigation', async () => {
  const { api, event, fetch } = bridge()
  const pending = api.filteredHistory({})
  event.senderFrame.url = 'overlay'
  await expect(pending).rejects.toThrow('Invalid history request')
  await expect(api.filteredHistory({})).rejects.toThrow('Invalid history request')
  expect(fetch).toHaveBeenCalledTimes(1)
})
