import { afterEach, expect, it, vi } from 'vitest'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { DiagnosticsSummary, watchDiagnostics } from '../src/StartupDiagnostics'
import { Dashboard } from '../src/main'
import { CardImport } from '../src/CardImport'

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

it('puts tracker controls, search and history before optional tools', () => {
  const page = renderToStaticMarkup(createElement(Dashboard))
  expect(page).toContain('构筑记牌器')
  expect(page).toContain('href="#/overlay"')
  for (const text of ['纯记牌模式', '查牌与速记', '本地战绩']) {
    expect(page).toContain(text)
    expect(page.indexOf(text)).toBeLessThan(page.indexOf('更多工具'))
  }
  expect(page).toContain('<details class="extra-tools">')
  expect(page).toContain('<details class="quick-notes">')
  expect(page).toContain('aria-label="速记标题"')
  expect(page).toContain('aria-label="速记内容"')
  expect(page).not.toContain('Ctrl+F')
  vi.stubGlobal('window', { hsCopilot: {} })
  const desktop = renderToStaticMarkup(createElement(Dashboard))
  expect(desktop).toContain('Alt+H')
  expect(desktop).toContain('Ctrl+F')
  expect(desktop).not.toContain('href="#/overlay"')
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

it('stops showing stale-log repairs and exact odds after the last game ends', () => {
  vi.useFakeTimers()
  const logs = { ...data.logs, last_event_at: 1000, ended: true }
  const deck = { received: 30, expected: 30, mapped: 30, missing: 0, ambiguous: 0, complete: true, exact: true }
  for (const now of [1000_000, 1030_000]) {
    vi.setSystemTime(now)
    const page = render({ ...data, logs, deck })
    expect(page).toContain('本局已结束 · 等待下一局')
    expect(page).toMatch(/最近事件 [\d:]+/)
    expect(page).toContain('精确概率暂停')
    expect(page).not.toMatch(/已停滞|检查日志是否仍在写入|精确概率可用/)
  }
  expect(render({ ...data, logs: { ...logs, status: 'error' } })).toContain('读取异常')
  expect(render({ ...data, logs: { ...logs, connected: false } })).toContain('未连接')
  expect(render({ ...data, logs: { ...logs, ended: false } })).toContain('请检查日志是否仍在写入')
})

it('distinguishes live exact data from a stale or disconnected log', () => {
  const complete = { ...data, deck: { received: 40, expected: 40, mapped: 40, missing: 0, ambiguous: 0, complete: true, exact: true } }
  expect(render(complete)).toContain('精确概率可用')
  expect(render(complete)).toContain('有余牌时显示下一抽和未来 2 至 10 抽')
  const stale = render({ ...complete, logs: { ...data.logs, last_event_at: 1 } })
  expect(stale).toContain('精确概率暂停')
  expect(stale).toContain('>已停滞</span>')
  expect(render({ ...complete, logs: { ...data.logs, status: 'waiting' } })).toContain('>等待对局</span>')
  expect(render({ ...complete, logs: { ...data.logs, connected: false } })).toContain('日志目录')
})

it('explains how an opening is confirmed only while the perspective wait is current', () => {
  const logs = { ...data.logs, status: 'waiting', wait_reason: 'perspective' }
  const html = render({ ...data, logs })
  expect(html).toContain('data-warning="false">等待确认己方</span>')
  expect(html).toContain('已收到对局日志')
  expect(html).toContain('换牌')
  expect(html).toContain('可用操作')
  expect(html).toContain('精确概率暂停')
  expect(html).not.toContain('等待对局')
  const complete = render({ ...data, logs,
    deck: { received: 40, expected: 40, mapped: 40, missing: 0, ambiguous: 0, complete: true, exact: true } })
  expect(complete).toContain('确认己方后再核对余牌和抽牌概率')
  expect(complete).not.toMatch(/等待日志同步和有效对局|精确概率可用/)
  const stale = render({ ...data, logs: { ...logs, last_event_at: 1 } })
  expect(stale).toContain('已停滞')
  expect(stale).not.toContain('等待确认己方')
})

it('explains unknown transfers only after the current log and deck are ready', () => {
  const deck = { received: 40, expected: 40, mapped: 40, missing: 0, ambiguous: 0, complete: true,
    exact: false, unknown_transfer: true }
  const page = render({ ...data, deck })
  expect(page).toContain('精确概率暂停')
  expect(page).toContain('转手的牌尚未确认')
  expect(page).toContain('核实后自动恢复')
  expect(page).not.toMatch(/等待换牌结束|精确概率可用/)
  const pending = render({ ...data, deck: { ...deck, unknown_transfer: false } })
  expect(pending).toContain('核对牌库组成')
  expect(pending).not.toContain('精确概率可用')
  for (const paused of [
    { ...data, deck, logs: { ...data.logs, last_event_at: 1 } },
    { ...data, deck: { ...deck, missing: 1 } },
    { ...data, deck: { ...deck, complete: false } },
    { ...data, deck: { ...deck, manual_reference: true } },
  ]) expect(render(paused)).not.toContain('转手')
  const recovered = render({ ...data, deck: { ...deck, unknown_transfer: false, exact: true } })
  expect(recovered).toContain('精确概率可用')
  expect(recovered).not.toContain('转手')
})

it('keeps routine diagnostics compact without hiding event time or probability limits', () => {
  const ready = { ...data, deck: { ...data.deck, expected: 30, mapped: 30, missing: 0, ambiguous: 0, complete: true, exact: true } }
  const html = render(ready)
  expect(html).toMatch(/最近事件 \d+:\d+:\d+/)
  expect(html).toContain('50 张 · demo')
  expect(html).toContain('牌表 30/30')
  expect(html).toContain('<summary>概率说明</summary><p>有余牌时显示下一抽和未来 2 至 10 抽的均匀抽取概率。</p>')
  expect(html).toContain('本机服务版本 · v' + data.version)
  expect(html).not.toMatch(/正在读取对局事件|按副本映射|缺失 0|冲突 0|已载入/)
  const manual = render({ ...ready, deck: { ...ready.deck, manual_reference: true } })
  expect(manual).toContain('已手选 · 余牌仅供参考')
  expect(manual).toContain('精确概率暂停')
  expect(manual).toContain('恢复自动识别')
  expect(manual).not.toContain('精确概率可用')
})

it.each([
  ['auto', null, false, '正在检查日志目录'],
  ['auto', 0, false, '未找到日志目录'],
  ['override', 0, false, '指定的日志目录不可用'],
  ['override', 1, false, '等待新的对局会话'],
  ['auto', 1, true, '尚未读到 Power.log'],
])('explains discovery for %s / %s / %s without displaying paths', (source, roots, found, hint) => {
  const page = render({
    ...data, logs: { ...data.logs, connected: false },
    log_discovery: { source, root_count: roots, session_found: found, power_found: false, path: 'PRIVATE_LOGS' },
  })
  expect(page).toContain(hint)
  expect(page).toContain('HS_LOGS_DIR')
  expect(page).toContain('Hearthstone_')
  expect(page).toContain('刷新记牌状态')
  expect(page).not.toContain('PRIVATE_LOGS')
})

it('keeps local card import on the first screen, including after a successful import', () => {
  const fresh = {
    ...data, catalog: { total: 0, patch: null, mixed: false },
    deck: { received: 0, expected: null, mapped: 0, missing: 0, ambiguous: 0, complete: false, exact: false },
  }
  const page = render(fresh)
  expect(page).toContain('没有卡表也能看双方数量')
  expect(page).toContain('选择套牌并排队')
  for (const html of [page, render(data)]) {
    expect(html).toContain('导入本地卡表')
    expect(html).toContain('type="file"')
    expect(html).not.toContain('知识库与速记')
  }
  expect(render({ ...data, deck: { ...data.deck, complete: true, exact: true } })).toContain('精确概率暂停')
  expect(render(null)).toContain('重新连接')
})

it('retains the import component in the same place when a diagnostic poll fails', () => {
  const ready = { ...data, deck: { ...data.deck, complete: true, exact: true, missing: 0, ambiguous: 0 } }
  const states = [ready, null, ready]
  const imports = states.map(data => {
    const grid = DiagnosticsSummary({ data })
    const panel = grid.props.children[1]
    const form = panel.props.children[1]
    expect([grid.type, panel.type, form.type]).toEqual(['section', 'div', CardImport])
    expect([grid.key, panel.key, form.key]).toEqual([null, null, null])
    return form.props.disabled
  })
  expect(imports).toEqual([false, true, false])
  expect(states.map(row => render(row).includes('精确概率可用'))).toEqual([true, false, true])
  expect(render(null)).toContain('type="file"')
  expect(render(null)).not.toContain('最近事件')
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
