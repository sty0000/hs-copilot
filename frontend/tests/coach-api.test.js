import { afterEach, expect, it, vi } from 'vitest'
import { requestCoach } from '../src/coachApi'

const service = 'abcdef0123456789'.repeat(2)
const controller = () => new AbortController()
const selected = () => ({
  name: 'private.log', size: 3,
  arrayBuffer: vi.fn(async () => new Uint8Array([1, 2, 3]).buffer),
})
const response = { schema: 'attack-coach-v2' }
const local = { location: { origin: 'http://127.0.0.1:5173' } }

afterEach(() => vi.unstubAllGlobals())

it('sends only the selected bytes and the explicit game and service stamps to loopback', async () => {
  vi.stubGlobal('window', local)
  const send = vi.fn(async () => ({ ok: true, json: async () => response }))
  vi.stubGlobal('fetch', send)
  expect(await requestCoach(selected(), 2, service, 0, controller().signal)).toEqual(response)
  const [url, options] = send.mock.calls[0]
  expect(url).toBe('http://127.0.0.1:8765/api/coach/log')
  expect(options).toMatchObject({
    method: 'POST', redirect: 'error', credentials: 'omit', referrerPolicy: 'no-referrer',
    headers: { 'Content-Type': 'application/octet-stream', 'X-Local-Coach': service,
      'X-Mode-Epoch': '0', 'X-Game-Number': '2' },
  })
  expect([...new Uint8Array(options.body)]).toEqual([1, 2, 3])
  expect(JSON.stringify(send.mock.calls)).not.toContain('private.log')
})

it('rejects unsuitable origins and invalid inputs before opening a log', async () => {
  const file = selected()
  const send = vi.fn()
  vi.stubGlobal('fetch', send)
  for (const origin of ['null', 'file:', 'https://example.com', 'http://localhost:5174']) {
    vi.stubGlobal('window', { location: { origin } })
    await expect(requestCoach(file, 2, service, 0, controller().signal)).rejects.toThrow()
  }
  vi.stubGlobal('window', local)
  for (const bad of [{ name: 'not.log.json' }, { size: 0 }, { size: 16 * 1024 * 1024 + 1 }]) {
    await expect(requestCoach({ ...file, ...bad }, 2, service, 0, controller().signal)).rejects.toThrow()
  }
  for (const [game, id, epoch] of [[0, service, 0], [1.2, service, 0], [2, '', 0], [2, service, -1]]) {
    await expect(requestCoach(file, game, id, epoch, controller().signal)).rejects.toThrow()
  }
  expect(file.arrayBuffer).not.toHaveBeenCalled()
  expect(send).not.toHaveBeenCalled()
})

it('never transmits a stale file read or an inconsistent size', async () => {
  const stop = controller()
  const send = vi.fn()
  vi.stubGlobal('fetch', send)
  vi.stubGlobal('window', local)
  const work = requestCoach(selected(), 1, service, 0, stop.signal)
  stop.abort()
  await expect(work).rejects.toThrow()
  await expect(requestCoach({ ...selected(), size: 5 }, 1, service, 0, controller().signal)).rejects.toThrow()
  expect(send).not.toHaveBeenCalled()
})

it('cancels only the outstanding desktop request and discards its late reply', async () => {
  const stop = controller()
  const send = vi.fn()
  const cancelCoach = vi.fn()
  const coachLog = vi.fn(async () => { stop.abort(); return response })
  vi.stubGlobal('window', { hsCopilot: { coachLog, cancelCoach } })
  vi.stubGlobal('fetch', send)
  await expect(requestCoach(selected(), 3, service, 4, stop.signal)).rejects.toThrow()
  const [id, data, game, stamp, epoch] = coachLog.mock.calls[0]
  expect([game, stamp, epoch]).toEqual([3, service, 4])
  expect([...new Uint8Array(data)]).toEqual([1, 2, 3])
  expect(cancelCoach).toHaveBeenCalledWith(id)
  expect(await requestCoach(selected(), 1, service, 0, controller().signal)).toEqual(response)
  expect(coachLog.mock.calls[1][0]).not.toBe(id)
  expect(send).not.toHaveBeenCalled()
})

it('does not surface private parser or file errors', async () => {
  vi.stubGlobal('window', local)
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, json: async () => { throw new Error('private') } })))
  await expect(requestCoach(selected(), 1, service, 2, controller().signal)).rejects.toThrow('本机复盘未完成')
})
