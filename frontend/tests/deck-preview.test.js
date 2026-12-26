import { afterEach, expect, it, vi } from 'vitest'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { DeckList, DeckPreview, requestPreview, singleDeckCode } from '../src/DeckPreview'

const code = 'AAECAQY='
const row = { dbf_id: 1, count: 2, status: 'mapped', cost: 0, name: '零费随从', owner_dbf_id: null }
const deck = {
  format: 'wild', size: 40, hero_dbf_id: 7, mapped: 37, missing: 2, ambiguous: 1,
  cards: [
    { ...row, dbf_id: 3, name: '高费牌', cost: 8 },
    { ...row, dbf_id: 2, name: 'UNTRUSTED', status: 'missing', cost: null },
    { ...row, dbf_id: 4, name: 'UNTRUSTED', status: 'ambiguous', count: 1, cost: null },
    row,
    ...Array.from({ length: 17 }, (_, i) => ({
      ...row, dbf_id: 10 + i, count: i ? 2 : 1, name: '补充牌' + i, cost: 3,
    })),
  ],
  sideboard: [{ ...row, name: '备选随从', dbf_id: 5, owner_dbf_id: 3 }],
}

afterEach(() => vi.unstubAllGlobals())

it('sends only one explicitly submitted code to the preview endpoint', async () => {
  const send = vi.fn(async () => ({ ok: true, json: async () => deck }))
  vi.stubGlobal('fetch', send)
  expect(singleDeckCode('  ' + code + '\n')).toBe(code)
  const text = '### PRIVATE_NAME\r\n# 卡牌\r\n ' + code + '\r\n# PRIVATE_NOTE'
  const signal = new AbortController().signal
  expect(await requestPreview('http://127.0.0.1:8765', text, signal)).toEqual(deck)
  expect(send).toHaveBeenCalledTimes(1)
  const [url, options] = send.mock.calls[0]
  expect(url).toBe('http://127.0.0.1:8765/api/deck/preview')
  expect(options.signal).toBe(signal)
  expect(options.redirect).toBe('error')
  expect(JSON.parse(options.body)).toEqual({ deckstring: code })
})

it.each(['', '# name', 'A', 'invalid', code + '\n' + code, code + '\nunrelated',
  'AA' + 'A'.repeat(1023), '#'.repeat(16385) + '\n' + code,
])('rejects ambiguous or oversized text locally, case %#', async text => {
  const send = vi.fn()
  vi.stubGlobal('fetch', send)
  await expect(requestPreview('', text, new AbortController().signal)).rejects.toThrow()
  expect(send).not.toHaveBeenCalled()
})

it('shows the structure check result, not a guess for missing or conflicting cards', () => {
  const html = renderToStaticMarkup(createElement(DeckList, { deck }))
  for (const text of ['狂野', '40 张', '英雄 #7', '映射 37', '未收录', '编号冲突', '备牌', '所属主牌 高费牌']) {
    expect(html).toContain(text)
  }
  expect(html.indexOf('零费随从')).toBeLessThan(html.indexOf('高费牌'))
  expect(html).toContain('>0</span>')
  expect(html).not.toContain('UNTRUSTED')
  const empty = renderToStaticMarkup(createElement(DeckPreview, { api: '' }))
  expect(empty).toContain('不会更换本局牌表')
  expect(empty).toContain('不判断当前环境合法性')
})

it('handles invalid codes, server errors and incomplete preview totals', async () => {
  const send = vi.fn().mockResolvedValueOnce({ status: 422, json: async () => ({ detail: '副本数无效' }) })
    .mockResolvedValueOnce({ ok: false, status: 503 })
    .mockResolvedValueOnce({ ok: true, json: async () => ({ ...deck, mapped: 0 }) })
  vi.stubGlobal('fetch', send)
  for (const msg of ['副本数无效', '本机服务', '无法确认']) {
    await expect(requestPreview('', code, new AbortController().signal)).rejects.toThrow(msg)
  }
})

it.each([
  { cards: deck.cards.slice(0, 4) },
  { cards: [null] },
  { cards: [...deck.cards.slice(1), row] },
  { sideboard: [{ ...row, owner_dbf_id: 800 }] },
  { ambiguous: 2, missing: 1 },
])('rejects malformed rows even when the summary adds up, case %#', async patch => {
  vi.stubGlobal('fetch', async () => ({ ok: true, json: async () => ({ ...deck, ...patch }) }))
  await expect(requestPreview('', code, new AbortController().signal)).rejects.toThrow('无法确认')
})
