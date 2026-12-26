import { afterEach, expect, it, vi } from 'vitest'
import { watchTrackerMode } from '../src/TrackerMode'
import { dashboardReadState, startDashboardRead } from '../src/dashboardRead'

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
  expect(seen.at(-1)).toMatchObject({ known: true, pure: false, serviceId: 'first' })
  await tick(4000)
  expect(seen.at(-1)).toMatchObject({ known: false, pure: true, error: true })
  expect(seen.at(-1).serviceId).toBeUndefined()
  await tick(1000)
  expect(seen.at(-1)).toMatchObject({ known: false, pure: true })
  fetch.mockResolvedValue(reply(state(false, 0, 'restarted')))
  await tick(1000)
  expect(seen.at(-1)).toMatchObject({ known: true, pure: false, serviceId: 'restarted' })
})

it('waits for a service and drops both late successes and stale errors after reconnecting', async () => {
  let finish, reject
  const apply = vi.fn(), failed = vi.fn()
  const read = vi.fn()
    .mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    .mockImplementationOnce(() => new Promise((_, fail) => { reject = fail }))
    .mockRejectedValueOnce(new Error('unavailable'))
    .mockResolvedValueOnce(() => apply('current'))
  startDashboardRead(undefined, read, failed)
  expect(read).not.toHaveBeenCalled()
  const stopFirst = startDashboardRead('first', read, failed)
  const stopSecond = startDashboardRead('first', read, failed)
  stopFirst()
  stopSecond()
  startDashboardRead('second', read, failed)
  await vi.waitFor(() => expect(failed).toHaveBeenCalledTimes(1))
  startDashboardRead('second', read, failed)
  finish(() => apply('old'))
  reject(new Error('late'))
  await vi.waitFor(() => expect(apply).toHaveBeenCalledTimes(1))
  expect(apply).toHaveBeenCalledWith('current')
  expect(failed).toHaveBeenCalledTimes(1)
})

it('withdraws already committed rows and actions immediately on pack, service or retry change', () => {
  const first = { serviceId: 'one', read: vi.fn(), attempt: 0 }
  const saved = { request: first, ok: true }
  expect(dashboardReadState(first, saved)).toEqual({ ready: true, failed: false })
  for (const request of [{ ...first, read: vi.fn() }, { ...first, serviceId: 'two' }, { ...first, attempt: 1 }]) {
    expect(dashboardReadState(request, saved)).toEqual({ ready: false, failed: false })
    expect(dashboardReadState(request, { request, ok: false })).toEqual({ ready: false, failed: true })
    expect(dashboardReadState(request, { request, ok: true })).toEqual({ ready: true, failed: false })
  }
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
