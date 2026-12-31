import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { expect, it } from 'vitest'
import { TrackerPanel, TurnStrip } from '../src/TrackerPanel'
import { DeckList } from '../src/DeckPreview'
import { DiagnosticsSummary, LOG_CONFIG_SNIPPET } from '../src/StartupDiagnostics'
import { buildHistoryCsv, opponentMatrix } from '../src/MatchHistory'
import { CardSearch } from '../src/CardSearch'
import runtime from '../electron/runtime-paths.cjs'

it('renders named secrets with elimination proofs, mechanic counters, resurrect pool, shuffle, sideboard and coin', () => {
  const tracker = {
    has_snapshot: true,
    turn_number: 6,
    active_turn_side: 'me',
    turn_timeout: 75,
    elapsed_seconds: 63,
    format_type: 'standard',
    game_type: 'ranked',
    board_attack: [5, 2],
    effective_attack: [9, 2],
    weapons: [{ card_id: 'WPN_1', attack: 3, durability: 2 }, null],
    fatigue: [1, 0],
    next_fatigue: [2, 1],
    zone_counts: { own_hand: 4, own_deck: 20, opponent_hand: 2, opponent_deck: 22 },
    hand_order_known: true,
    faces: {
      CORE_EX1_287: { name: '法术反制', cost: 3, card_type: 'SPELL' },
      CORE_LOOT_101: { name: '爆炸符文', cost: 3, card_type: 'SPELL' },
      BOUNCED_1: { name: '洛欧塞布', cost: 5, card_type: 'MINION' },
      GEN_SRC: { name: '潮起潮落', cost: 2, card_type: 'SPELL' },
      DEAD_1: { name: '淤泥喷射者', cost: 5, card_type: 'MINION' },
      TRADE_1: { name: '蛇软', cost: 3, card_type: 'MINION' },
      ETC_080: { name: '乐队经理精英牛头人酋长', cost: 4, card_type: 'MINION' },
      SB_1: { name: '蒸汽清洁器', cost: 5, card_type: 'MINION' },
    },
    remaining_deck: { exact: true, draws: 3, cards: [{ card_id: 'TRADE_1', remaining: 1, next_draw: 0.05, within_draws: 0.15 }], depleted: [] },
    sideboard: [{ owner_card_id: 'ETC_080', card_id: 'SB_1', count: 1 }],
    held_cards: [
      { turns: 5, source: 'coin', arrival: 'opening' },
      { turns: 1, source: 'returned', arrival: 5, known_card_id: 'BOUNCED_1' },
      { turns: 0, source: 'generated', arrival: 6, creator_card_id: 'GEN_SRC' },
    ],
    secret_slots: [{
      candidates: ['minion', 'attack', 'other'],
      excluded: ['spell'],
      excluded_at: { spell: 4 },
      pool_scope: 'class_format',
      secret_class: 'MAGE',
      named_candidates: [{ card_id: 'CORE_LOOT_101', trigger: 'minion' }],
      eliminated_cards: [{ card_id: 'CORE_EX1_287', trigger: 'spell', turn: 4, reason: '施法未触发' }],
    }],
    mechanic_counters: {
      me: { corpses: 6, spells_played: 4, spell_schools: ['FIRE', 'FROST'], cards_played_this_turn: 2 },
      opponent: { excavate: 3 },
    },
    death_history: [{ turn: 4, side: 'me', card_id: 'DEAD_1' }, { turn: 5, side: 'me', card_id: 'DEAD_1' }],
    resurrect_pool: {
      me: { total: 2, known_total: 2, distinct: 1, unknown_deaths: 0, minions: [{ card_id: 'DEAD_1', count: 2, chance: 1, distinct_chance: 1 }] },
      opponent: { total: 0, known_total: 0, distinct: 0, unknown_deaths: 0, minions: [] },
    },
    shuffle_history: [{ turn: 3, side: 'me', card_id: 'TRADE_1', source: 'HAND' }],
    own_played_counts: {},
    opponent_played_counts: {},
    play_history: [],
  }

  const strip = renderToStaticMarkup(React.createElement(TurnStrip, { tracker, turn: 6, live: true }))
  expect(strip).toContain('己方')
  expect(strip).toContain('剩12s')
  expect(strip).toContain('data-rope="true"')
  expect(strip).toContain('可攻 9 / 2')
  expect(strip).toContain('武器 3/2 / —')
  expect(strip).toContain('(-2/-1)')

  const panel = renderToStaticMarkup(React.createElement(TrackerPanel, { tracker, turn: 6, live: true, glance: true, dualRail: true }))
  expect(panel).toContain('dual-rail-grid')
  expect(panel).toContain('尸体 6')
  expect(panel).toContain('法术 4 (火/冰)')
  expect(panel).toContain('发掘 3')
  expect(panel).toContain('标准 · 法师')
  expect(panel).toContain('爆炸符文')
  expect(panel).toContain('法术反制')
  expect(panel).toContain('T4 施法未触发')
  expect(panel).toContain('硬币')
  expect(panel).toContain('洛欧塞布')
  expect(panel).toContain('← 潮起潮落')
  expect(panel).toContain('蒸汽清洁器')
  expect(panel).toContain('可复活随从池')
  expect(panel).toContain('淤泥喷射者')
  expect(panel).toContain('洗入牌库')
  expect(panel).toContain('手牌洗回')
})

it('clamps dual-rail wide overlay bounds to monitor workArea', () => {
  expect(runtime.overlayBounds({ x: 0, y: 0, width: 1920, height: 1040 }, null, 1, 680)).toEqual({
    width: 680, height: 720, x: 1240, y: 0,
  })
  expect(runtime.overlayBounds({ x: 0, y: 0, width: 600, height: 700 }, null, 1, 680)).toEqual({
    width: 600, height: 700, x: 0, y: 0,
  })
})

it('renders constructed search filters, mana curve, log.config onboarding guide, and history matrix/CSV', () => {
  const search = renderToStaticMarkup(React.createElement(CardSearch, { api: 'http://127.0.0.1:8765' }))
  expect(search).toContain('仅构筑可收藏')
  expect(search).toContain('全部职业')
  expect(search).toContain('7+ 费')

  const curve = renderToStaticMarkup(React.createElement(DeckList, {
    deck: {
      format: 'standard', hero_dbf_id: 637, size: 30, mapped: 30, missing: 0, ambiguous: 0, sideboard: [],
      cards: [
        { dbf_id: 1, owner_dbf_id: null, count: 2, status: 'mapped', name: '低费', cost: 1 },
        { dbf_id: 2, owner_dbf_id: null, count: 2, status: 'mapped', name: '高费', cost: 9 },
      ],
    },
  }))
  expect(curve).toContain('aria-label="法力曲线"')
  expect(curve).toContain('1 费：2 张')
  expect(curve).toContain('7+ 费：2 张')

  const diag = renderToStaticMarkup(React.createElement(DiagnosticsSummary, {
    data: {
      version: '0.2.0-rc.1',
      logs: { connected: false, status: 'disconnected', last_event_at: null, stale_after_seconds: 30 },
      log_config: { status: 'incomplete', missing: ['Power.Verbose', 'Decks.FilePrinting'] },
      catalog: { total: 0, patch: null, mixed: false },
      deck: { received: 0, expected: null, mapped: 0, missing: 0, ambiguous: 0, complete: false, exact: false },
    },
  }))
  expect(diag).toContain('log.config 缺少必要日志项')
  expect(diag).toContain('Power.Verbose、Decks.FilePrinting')
  expect(diag).toContain('复制 log.config 配置')
  expect(LOG_CONFIG_SNIPPET).toContain('Verbose=True')

  const groups = [
    { own: 'MAGE', opponent: 'WARRIOR', first: true, win: 3, loss: 1, tie: 0, unknown: 0 },
    { own: 'MAGE', opponent: 'WARRIOR', first: false, win: 1, loss: 1, tie: 0, unknown: 0 },
    { own: 'MAGE', opponent: 'HUNTER', first: true, win: 0, loss: 2, tie: 0, unknown: 0 },
  ]
  const matrix = opponentMatrix(groups, { own: 'all', opponent: 'all', first: 'all' })
  expect(matrix[0]).toMatchObject({ opponent: 'WARRIOR', win: 4, loss: 2, total: 6 })
  expect(matrix[1]).toMatchObject({ opponent: 'HUNTER', win: 0, loss: 2, total: 2 })
  const csv = buildHistoryCsv(groups, { own: 'all', opponent: 'all', first: 'all' })
  expect(csv).toContain('法师,战士,先手,3,1,0,0,75.0%')
  expect(csv).toContain('法师,猎人,先手,0,2,0,0,0.0%')
})

it('exposes mode/format history filters without time tracking, unreadable log.config, and zero-candidate secret hint', async () => {
  const { HistoryCard } = await import('../src/MatchHistory')
  const noop = () => {}
  // 1. Mode & format filters accessible even when time recording is disabled
  const historyHtml = renderToStaticMarkup(React.createElement(HistoryCard, {
    api: 'http://127.0.0.1:8765',
    onChange: noop,
    onMatchups: noop,
    onVersions: noop,
    onTimes: noop,
    view: {
      enabled: true,
      win_rate: 2 / 3,
      counts: { win: 2, loss: 1, tie: 0, unknown: 0 },
      recent: ['win', 'loss', 'win'],
      matchups: {
        enabled: true,
        recorded: 3,
        groups: [{ own: 'MAGE', opponent: 'WARRIOR', first: true, win: 2, loss: 1, tie: 0, unknown: 0 }],
        recent: [],
      },
      times: { enabled: false, recorded: 0 },
    },
  }))
  expect(historyHtml).toContain('name="game_type"')
  expect(historyHtml).toContain('name="format"')
  expect(historyHtml).not.toContain('name="period"')

  // 2. StartupDiagnostics surfaces unreadable log.config guidance
  const unreadableDiag = renderToStaticMarkup(React.createElement(DiagnosticsSummary, {
    data: {
      version: '0.2.0-rc.1',
      logs: { connected: false, status: 'disconnected', last_event_at: null, stale_after_seconds: 30 },
      log_config: { status: 'unreadable', missing: [] },
      catalog: { total: 100, patch: 'test', mixed: false },
      deck: { received: 0, expected: null, mapped: 0, missing: 0, ambiguous: 0, complete: false, exact: false },
    },
  }))
  expect(unreadableDiag).toContain('无法读取炉石 log.config')

  // 3. SecretDetails shows 0-remaining off-class/generated hint when all class candidates are eliminated
  const emptySecret = renderToStaticMarkup(React.createElement(TrackerPanel, {
    turn: 5,
    live: true,
    tracker: {
      has_snapshot: true,
      turn_number: 5,
      format_type: 'standard',
      zone_counts: { own_hand: 3, own_deck: 20, opponent_hand: 3, opponent_deck: 20 },
      faces: { CORE_EX1_287: { name: '法术反制', cost: 3, card_type: 'SPELL' } },
      remaining_deck: { exact: false, cards: [] },
      held_cards: [],
      secret_slots: [{
        candidates: ['other'],
        excluded: ['spell'],
        excluded_at: { spell: 4 },
        pool_scope: 'class_format',
        secret_class: 'MAGE',
        named_candidates: [],
        eliminated_cards: [{ card_id: 'CORE_EX1_287', trigger: 'spell', turn: 4, reason: '施法未触发' }],
      }],
      own_played_counts: {},
      opponent_played_counts: {},
      play_history: [],
    },
  }))
  expect(emptySecret).toContain('剩余 0 种（可能来自衍生/跨职业）')

  // 4. Multi-secret slot (excluded empty, named eliminated non-empty) derives active triggers without contradicting eliminations
  const multiSecret = renderToStaticMarkup(React.createElement(TrackerPanel, {
    turn: 5,
    live: true,
    tracker: {
      has_snapshot: true,
      turn_number: 5,
      format_type: 'standard',
      zone_counts: { own_hand: 3, own_deck: 20, opponent_hand: 3, opponent_deck: 20 },
      faces: {
        CORE_EX1_287: { name: '法术反制', cost: 3, card_type: 'SPELL' },
        CORE_LOOT_101: { name: '爆炸符文', cost: 3, card_type: 'SPELL' },
      },
      remaining_deck: { exact: false, cards: [] },
      held_cards: [],
      secret_slots: [{
        candidates: ['spell', 'minion', 'attack', 'other'],
        excluded: [],
        excluded_at: {},
        pool_scope: 'class_format',
        secret_class: 'MAGE',
        named_candidates: [{ card_id: 'CORE_LOOT_101', trigger: 'minion' }],
        eliminated_cards: [{ card_id: 'CORE_EX1_287', trigger: 'spell', turn: 5, reason: '施法未触发' }],
      }],
      own_played_counts: {},
      opponent_played_counts: {},
      play_history: [],
    },
  }))
  expect(multiSecret).toContain('奥秘候选 1 · 下怪必触发')
  expect(multiSecret).not.toContain('施法必触发')
})
