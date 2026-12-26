import { afterEach, expect, it, vi } from 'vitest'
import { watchTrackerMode } from '../src/TrackerMode'

const state = (tracker_only = false, epoch = 1, service_id = 'first') => ({
  tracker_only, state_revision: epoch + 4, mode_epoch: epoch, service_id,
})
const reply = data => ({ ok: true, json: async () => data })
const tick = (ms = 0) => vi.advanceTimersByTimeAsync(ms)
let watch
function setup(fetch, channel) {
  vi.useFakeTimers()
  vi.stubGlobal('fetch', fetch)
  vi.stubGlobal('BroadcastChannel', channel)
  const seen = []
  watch = watchTrackerMode('', value => seen.push(value))
  return seen
}

afterEach(() => {
  watch?.stop()
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

it('closes coaching on timeout and ignores stale snapshots but accepts a restarted service', async () => {
  const fetch = vi.fn()
    .mockResolvedValueOnce(reply(state(false, 3)))
    .mockImplementationOnce((_, { signal }) => new Promise((_, reject) => signal.addEventListener('abort', reject)))
    .mockResolvedValue(reply(state(false, 2)))
  const seen = setup(fetch)
  await tick()
  expect(seen.at(-1)).toMatchObject({ known: true, pure: false })
  await tick(4000)
  expect(seen.at(-1)).toMatchObject({ known: false, pure: true, error: true })
  await tick(1000)
  expect(seen.at(-1)).toMatchObject({ known: false, pure: true })
  fetch.mockResolvedValue(reply(state(false, 0, 'restarted')))
  await tick(1000)
  expect(seen.at(-1)).toMatchObject({ known: true, pure: false })
})

it('serializes rapid toggles and checks the current service after an acknowledgement', async () => {
  let finish
  const fetch = vi.fn()
    .mockResolvedValueOnce(reply(state(true)))
    .mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    .mockResolvedValueOnce(reply(state(true, 3)))
  const seen = setup(fetch)
  await tick()
  const change = watch.setEnabled(false)
  await watch.setEnabled(true)
  expect(seen.at(-1)).toMatchObject({ busy: true, pure: true })
  expect(fetch).toHaveBeenCalledTimes(2)
  expect(fetch.mock.calls[1][1].body).toBe('{"enabled":false}')
  finish(reply(state(false, 2)))
  await change
  expect(seen.every(row => row.pure)).toBe(true)
  expect(seen.at(-1)).toMatchObject({ known: true, busy: false })
})

it('treats a broadcast only as invalidation and ignores late reads and events after disposal', async () => {
  let channel, late
  class Channel {
    constructor() { channel = this }
    close = vi.fn()
  }
  const fetch = vi.fn()
    .mockResolvedValueOnce(reply(state(false)))
    .mockImplementationOnce(() => new Promise(resolve => { late = resolve }))
    .mockResolvedValueOnce(reply(state(true, 2)))
  const seen = setup(fetch, Channel)
  await tick(1000)
  channel.onmessage({ data: 'invalidate' })
  expect(seen.at(-1)).toMatchObject({ known: false, pure: true })
  await tick()
  late(reply(state(false, 0, 'old-service')))
  await tick()
  expect(seen.at(-1)).toMatchObject({ known: true, pure: true })
  watch.stop()
  channel.onmessage({ data: 'invalidate' })
  await tick(2000)
  expect(fetch).toHaveBeenCalledTimes(3)
  expect(channel.close).toHaveBeenCalledOnce()
})
