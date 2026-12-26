import { afterEach, expect, it, vi } from 'vitest'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { DiagnosticsSummary, watchDiagnostics } from '../src/StartupDiagnostics'

const data = {
  version: 'test',
  logs: { connected: true, status: 'live', stale_after_seconds: 30, last_event_at: Date.now() / 1000 },
  catalog: { total: 50, mixed: false, patch: 'demo' },
  deck: { received: 30, expected: 40, mapped: 27, missing: 2, ambiguous: 1, complete: false, exact: false },
}
const render = data => renderToStaticMarkup(createElement(DiagnosticsSummary, { data }))

afterEach(() => {
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

it('reports incomplete mappings by copy, with recovery steps and no raw log paths', () => {
  const text = render({ ...data, logs: { ...data.logs, active_session: 'private-folder' } })
  for (const label of ['30/40', '映射 27', '缺失 2', '冲突 1', '精确概率暂停', '导入', '重复映射', 'demo']) {
    expect(text).toContain(label)
  }
  expect(text).not.toContain('private-folder')
  expect(render({ ...data, catalog: { total: 0, mixed: false, patch: null } })).toContain('版本未知')
  expect(render(null)).toContain('8765')
})

it('distinguishes live exact data from a stale or disconnected log', () => {
  const complete = { ...data, deck: { received: 40, expected: 40, mapped: 40, missing: 0, ambiguous: 0, complete: true, exact: true } }
  expect(render(complete)).toContain('精确概率可用')
  expect(render({ ...complete, logs: { ...data.logs, last_event_at: 1 } })).toContain('精确概率暂停')
  expect(render({ ...complete, logs: { ...data.logs, connected: false } })).toContain('日志目录')
})

it('drops stale results on HTTP errors and timeout, then recovers and stops polling', async () => {
  vi.useFakeTimers()
  const ok = { ok: true, json: async () => data }
  const request = vi.fn().mockResolvedValueOnce(ok).mockResolvedValueOnce({ ok: false })
    .mockImplementationOnce((_, { signal }) => new Promise((_, reject) => signal.addEventListener('abort', reject)))
    .mockResolvedValue(ok)
  vi.stubGlobal('fetch', request)
  const values = []
  const stop = watchDiagnostics('', result => values.push(result))
  await vi.advanceTimersByTimeAsync(15000)
  stop()
  await vi.advanceTimersByTimeAsync(5000)
  expect(values).toEqual([data, null, null, data])
  expect(request).toHaveBeenCalledTimes(4)
})
