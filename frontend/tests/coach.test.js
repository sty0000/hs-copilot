import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { expect, it, vi } from 'vitest'
import { CoachPanel, LessonView, SequenceView, SkippedView, detailedReport, readCoachReport, selectedGame } from '../src/Coach'

const lesson = {
  game: 2, turn: 4, player: 2, attacker: 1,
  actual: { target: 0, damage: 4, board_margin: -1 },
  alternatives: [{ target: 2, damage: 0, board_margin: 2 }],
}
const report = { schema: 'attack-coach-v1', completed_games: 1, attacks: 3, lessons: [lesson] }
const file = data => ({ name: 'report.json', size: 800, text: vi.fn().mockResolvedValue(JSON.stringify(data)) })
const skip = { game: 2, turn: 5, player: 1, reason: 'deathrattle' }
const detail = { ...report, schema: 'attack-coach-v2', game: 2,
  skipped: [skip, { game: 2, turn: 0, player: 0, reason: 'source' }] }
const sequence = {
  game: 2, turn: 4, player: 2, attacker: 1, target: 0, other_attacker: 3, other_target: 2,
  forward: { damage: -1, board_margin: -2, survivors: 1 },
  reverse: { damage: 2, board_margin: -2, survivors: 1 },
}
const combat = { ...detail, schema: 'attack-coach-v3', sequences: [sequence] }

it('keeps negative net damage exclusive to v3 and describes defender healing', async () => {
  const heal = { target: 2, damage: -5, board_margin: -2 }
  const lessons = [{ ...lesson, alternatives: [heal] }, { ...lesson, actual: heal, alternatives: [lesson.actual] }]
  const data = detailedReport({ ...combat, attacks: 4, lessons }, 2)
  for (const item of data.lessons) {
    const html = renderToStaticMarkup(React.createElement(LessonView, { lesson: item, combat: true }))
    expect(html).toContain('守方吸血回复 5 点')
    expect(html).not.toContain('造成 -5')
  }
  for (const item of lessons) {
    const repeated = [lesson, item]
    await expect(readCoachReport(file({ ...report, lessons: repeated }))).rejects.toThrow()
    expect(() => detailedReport({ ...detail, attacks: 4, lessons: repeated }, 2)).toThrow()
  }
})

it('displays both simulated orders from the original positions without claiming the next play', () => {
  const data = detailedReport(combat, 2)
  const html = renderToStaticMarkup(React.createElement(SequenceView, { sequences: data.sequences }))
  expect(html).toContain('模拟两步攻击顺序')
  expect(html).toContain('第一步前')
  expect(html).toContain('A 随从 #1 攻击对方英雄 · B 随从 #3 攻击对方随从 #2')
  expect(html).toContain('A → B · 守方吸血后血甲净增 1 点')
  expect(html).toContain('B → A · 敌方血甲净减 2 点 · 场攻差 -2 · 行动方存活 1 个随从')
  expect(renderToStaticMarkup(React.createElement(SequenceView, { sequences: [] }))).toBe('')
})

it('rejects incomplete, out-of-range, unrelated and extra sequence data', () => {
  expect(() => detailedReport({ ...detail, sequences: [] }, 2)).toThrow()
  expect(() => detailedReport({ ...detail, schema: 'attack-coach-v3' }, 2)).toThrow()
  expect(() => detailedReport({ ...combat, sequences: Array(4).fill(sequence) }, 2)).toThrow()
  for (const change of [
    { game: 1 }, { turn: 0 }, { player: 3 }, { attacker: 0 }, { other_attacker: 8 }, { other_attacker: 1 },
    { target: -1 }, { other_target: 8 }, { raw: 'hidden' }, { forward: sequence.reverse },
    ...[{ survivors: 8 }, { damage: 1.5 }, { board_margin: '1' }, { label: 'private' }]
      .map(delta => ({ reverse: { ...sequence.reverse, ...delta } })),
  ]) expect(() => detailedReport({ ...combat, sequences: [{ ...sequence, ...change }] }, 2)).toThrow()
})

it('requires an explicit positive game and a nonempty bounded log file before generating a report', () => {
  const log = { name: 'Power.log', size: 16 * 1024 * 1024 }
  expect(selectedGame(log, '2')).toBe(2)
  for (const number of ['', '0', '-1', '1.5', '1e2', ' 1', '129', '9007199254740992']) {
    expect(selectedGame(log, number)).toBeUndefined()
  }
  for (const invalid of [undefined, { ...log, name: 'fake.log.txt' }, { ...log, size: 0 },
    { ...log, size: log.size + 1 }]) expect(selectedGame(invalid, '1')).toBeUndefined()
})

it('renders only known skip reasons with their selected game, turn and acting side', async () => {
  const data = detailedReport(detail, 2)
  const html = renderToStaticMarkup(React.createElement(SkippedView, { skipped: data.skipped }))
  expect(html).toContain('第 2 局 · 回合 5 · 玩家 1 · 亡语结算不确定')
  expect(html).toContain('回合 未知 · 玩家 未知')
  await expect(readCoachReport(file(detail))).rejects.toThrow()
})

it('rejects misattributed games, missing attacks, malformed lessons and unexpected log fields', () => {
  expect(() => detailedReport(detail, 1)).toThrow()
  for (const change of [
    { schema: 'attack-coach-v1' }, { raw: 'private' }, { attacks: 2 }, { attacks: 4 }, { completed_games: 2 },
    { lessons: [{ ...lesson, game: 1 }] }, { lessons: [{ ...lesson, attacker: 8 }] },
    ...[{ game: 1 }, { player: 3 }, { turn: -1 }, { reason: 'constructor' }, { reason: 'private' }, { raw: 'text' }]
      .map(delta => ({ skipped: [{ ...skip, ...delta }, skip] })),
  ]) expect(() => detailedReport({ ...detail, ...change }, 2)).toThrow()
})

it('only exposes a closed panel until the user opens it and the service confirms mode', () => {
  const html = renderToStaticMarkup(React.createElement(CoachPanel))
  expect(html).toContain('查看攻击对照')
  expect(html).not.toContain('type="file"')
})

it('compares effective damage and resulting board attack from the acting side', async () => {
  const data = await readCoachReport(file(report))
  const html = renderToStaticMarkup(React.createElement(LessonView, { lesson: data.lessons[0] }))
  expect(html).toContain('玩家 2 的随从 #1')
  expect(html).toContain('实战攻击对方英雄')
  expect(html).toContain('改打对方随从 #2 · 有效伤害 -4 · 场攻差 +3')
  expect(html).toContain('放弃部分伤害换取场攻')
})

it('rejects raw logs or oversized files before reading bytes', async () => {
  for (const overrides of [{ name: 'Power.log' }, { size: 2_000_001 }]) {
    const selected = { ...file(report), ...overrides }
    await expect(readCoachReport(selected)).rejects.toThrow()
    expect(selected.text).not.toHaveBeenCalled()
  }
})

it('rejects unknown fields, invalid counters, positions, text or duplicate alternatives', async () => {
  for (const change of [
    { schema: 'unknown' }, { attacks: 0 }, { source: 'unexpected' }, { completed_games: 0 },
    ...[{ attacker: 8 }, { turn: -1 }, { player: 0 }, { alternatives: [] },
      { alternatives: [lesson.actual] }, { actual: { ...lesson.actual, target: 8 } },
      { actual: { ...lesson.actual, damage: '12' } }, { actual: { ...lesson.actual, label: 'unknown' } },
    ].map(delta => ({ lessons: [{ ...lesson, ...delta }] })),
  ]) await expect(readCoachReport(file({ ...report, ...change }))).rejects.toThrow()
})
