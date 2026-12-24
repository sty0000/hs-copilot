import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { expect, it, vi } from 'vitest'
import { CoachPanel, LessonView, readCoachReport } from '../src/Coach'

const lesson = {
  game: 2, turn: 4, player: 2, attacker: 1,
  actual: { target: 0, damage: 4, board_margin: -1 },
  alternatives: [{ target: 2, damage: 0, board_margin: 2 }],
}
const report = { schema: 'attack-coach-v1', completed_games: 1, attacks: 3, lessons: [lesson] }
const file = data => ({ name: 'report.json', size: 800, text: vi.fn().mockResolvedValue(JSON.stringify(data)) })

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
