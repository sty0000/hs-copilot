import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { bindCardSearchShortcut, CardMatches, CardSearch, searchCards, searchResults } from '../src/CardSearch'

const api = 'http://127.0.0.1:8765'
const card = i => ({ card_id: 'C' + i, name: '名称' + i, text: '效果' + i,
  card_type: 'MINION', cost: 0, attack: 0, health: 2, durability: null })
const reply = cards => ({ ok: true, json: async () => ({ cards }) })
const tick = ms => vi.advanceTimersByTimeAsync(ms)

beforeEach(() => {
  vi.useFakeTimers()
  vi.stubGlobal('fetch', vi.fn())
})
afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

it('keeps the query waiting for service and replaces results on a new query or service', () => {
  const results = (serviceId, value = '火球') => searchResults({ api, serviceId }, value)
  expect(results('a', '  ')).toBeNull()
  expect(renderToStaticMarkup(results(undefined))).toContain('等待本机服务')
  expect(renderToStaticMarkup(results('a'))).toContain('正在查找')
  expect(results('a').key).not.toBe(results('b').key)
  expect(results('a').key).not.toBe(results('a', '冰枪').key)
  expect(fetch).not.toHaveBeenCalled()
})

it('labels local search and reveals the remaining matches after the first three', () => {
  const field = renderToStaticMarkup(createElement(CardSearch, { api }))
  expect(field).toContain('role="searchbox"')
  expect(field).toContain('aria-label="搜索本机卡牌名称或效果"')
  const [visible, more] = renderToStaticMarkup(createElement(CardMatches, { cards: [1, 2, 3, 4].map(card) })).split('<details>')
  expect(visible).toContain('0 费')
  expect(visible).toContain('攻击 0')
  expect(visible).toContain('名称3')
  expect(visible).not.toContain('名称4')
  expect(more).toContain('名称4')
})

it('reserves Ctrl+F for local lookup only while the desktop dashboard is mounted', () => {
  const addEventListener = vi.fn(), removeEventListener = vi.fn()
  const input = { focus: vi.fn(), select: vi.fn(), tagName: 'INPUT', type: 'text' }
  const field = () => renderToStaticMarkup(createElement(CardSearch, { api }))
  vi.stubGlobal('window', { addEventListener, removeEventListener })
  expect(field()).not.toContain('Ctrl+F')
  expect(bindCardSearchShortcut(input)).toBeUndefined()
  expect(addEventListener).not.toHaveBeenCalled()

  window.hsCopilot = {}
  expect(field()).toContain('aria-keyshortcuts="Control+F"')
  expect(field()).toContain('Ctrl+F')
  const stop = bindCardSearchShortcut(input)
  const [[name, find]] = addEventListener.mock.calls
  expect(name).toBe('keydown')
  const shortcut = { key: 'f', ctrlKey: true, preventDefault: vi.fn() }
  for (const override of [
    { defaultPrevented: true }, { isComposing: true }, { altKey: true }, { metaKey: true },
    { shiftKey: true }, { ctrlKey: false }, { key: 'g' }, { target: { isContentEditable: true } },
    ...['INPUT', 'SELECT', 'TEXTAREA'].map(tagName => ({ target: { tagName } })),
  ]) find({ ...shortcut, ...override })
  expect(shortcut.preventDefault).not.toHaveBeenCalled()
  expect(input.focus).not.toHaveBeenCalled()
  expect(input.select).not.toHaveBeenCalled()
  find({ ...shortcut, target: { tagName: 'INPUT', type: 'checkbox' } })
  find({ ...shortcut, key: 'F', target: input })
  expect(shortcut.preventDefault).toHaveBeenCalledTimes(2)
  expect(input.focus).toHaveBeenCalledTimes(2)
  expect(input.select).toHaveBeenCalledTimes(2)
  stop()
  expect(removeEventListener).toHaveBeenCalledWith(name, find)
})

it('debounces locally, encodes the query and limits returned matches to twelve', async () => {
  const cards = Array.from({ length: 13 }, (_, i) => card(i))
  fetch.mockResolvedValue(reply(cards))
  const publish = vi.fn()
  const cancel = searchCards(api, '火', publish)
  await tick(199)
  cancel()
  searchCards(api, '火&冰', publish)
  await tick(199)
  expect(fetch).not.toHaveBeenCalled()
  await tick(1)
  expect(fetch).toHaveBeenCalledTimes(1)
  expect(fetch).toHaveBeenCalledWith(api + '/api/knowledge/cards?q=' + encodeURIComponent('火&冰') + '&limit=12',
    expect.objectContaining({ cache: 'no-store', redirect: 'error', credentials: 'omit', referrerPolicy: 'no-referrer' }))
  expect(publish.mock.calls).toEqual([[cards.slice(0, 12)]])
})

it('discards a late body even after the same query succeeds on a restarted service', async () => {
  let finish
  fetch.mockResolvedValueOnce({ ok: true, json: () => new Promise(resolve => { finish = resolve }) })
    .mockResolvedValueOnce(reply([card(2)]))
  const publish = vi.fn()
  const stop = searchCards(api, '冰枪', publish)
  await tick(200)
  stop()
  expect(fetch.mock.calls[0][1].signal.aborted).toBe(true)
  searchCards(api, '冰枪', publish)
  await tick(200)
  finish({ cards: [card(1)] })
  await tick(5000)
  expect(publish.mock.calls).toEqual([[[card(2)]]])
})

it('accepts nullable catalog fields and keeps only display data', async () => {
  fetch.mockResolvedValue(reply([{ card_id: 'C1', name: null, text: null, source_data: 'unused' }]))
  const publish = vi.fn()
  searchCards(api, 'C1', publish)
  await tick(200)
  expect(publish).toHaveBeenCalledWith([{ card_id: 'C1', name: 'C1', text: '', card_type: '',
    attack: null, health: null, cost: null, durability: null }])
})

it('distinguishes timeout and malformed data from an empty retry result', async () => {
  let finish
  fetch.mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    .mockResolvedValueOnce(reply([null])).mockResolvedValueOnce(reply([]))
  const publish = vi.fn()
  searchCards(api, '效果', publish)
  await tick(3700)
  expect(fetch.mock.calls[0][1].signal.aborted).toBe(true)
  finish(reply([card(1)]))
  for (let i = 0; i < 2; i++) {
    searchCards(api, '效果', publish)
    await tick(200)
  }
  expect(publish.mock.calls).toEqual([['failed'], ['failed'], [[]]])
})
