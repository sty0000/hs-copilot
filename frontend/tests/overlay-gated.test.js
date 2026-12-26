import React from 'react'
import fs from 'node:fs'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { currentAnalysis, GATED_MODE, GateSummary, ModelAdvice, requestOverlayAnalysis, RouteCard, RouteRisk, trackerSnapshot } from '../src/main'
import { canAnalyze } from '../src/logHealth'

const state = { hand: ['A'], board: [{ card_id: 'B', attack: 2 }], turn: 3 }
const live = () => ({
  ...state, current_player: 'me', hero_health: 30, opponent_health: 5,
  log_status: { status: 'live', connected: true, last_event_at: Date.now() / 1000, stale_after_seconds: 30 },
})
const response = {
  gate: 'gate3', chosen_line_id: 1, risk_anchor_source: 'cvar', reason: '先破盾',
  routes: [
    { line_id: 0, label: '稳健', score: 10, actions: ['保留法力'], lethal_probability: 0.1, die_next_turn_probability: 0.15 },
    { line_id: 1, label: '节奏', score: 9, actions: ['攻击', '出牌'], lethal_probability: 0.5, die_next_turn_probability: 0.2, risk: { cvar: -0.125 } },
  ],
}

function serve(data, ok = true) {
  const fetch = vi.fn().mockResolvedValue({ ok, status: ok ? 200 : 503, json: async () => data })
  vi.stubGlobal('fetch', fetch)
  return fetch
}

afterEach(() => vi.unstubAllGlobals())

describe('Overlay gated analysis', () => {
  const render = (component, props) => renderToStaticMarkup(React.createElement(component, props))
  const exact = { damage_basis: 'exact', simulated_damage: 5, lethal_verified: true, next_turn_risk: null }
  it.each(['已确认斩杀，概率 0.99', 'Verified lethal', '斩杀概率 0.99', '斩杀已验真'])('filters unsupported claims from model advice: %s', async claim => {
    serve({ ...response, reason: claim })
    const data = await requestOverlayAnalysis(GATED_MODE, state)
    expect(render(GateSummary, { decision: data.decision })).not.toContain(claim)
    expect(render(ModelAdvice, { text: claim })).not.toContain(claim)
    const recommended = '行动顺序与数值以引擎路线卡为准。'
    const html = render(ModelAdvice, { text: { recommended, tempo: claim, defense: '验真结果请查看路线卡' } })
    expect(html).not.toContain(claim)
    expect(html).toContain(recommended)
    expect(html).toContain('验真结果请查看路线卡')
    expect(render(ModelAdvice, { text: '先破盾' })).toContain('模型意见')
  })

  it.each([0, 1, GATED_MODE])('rejects out-of-range legacy probabilities in mode %i', async mode => {
    for (const invalid of [{ lethal_probability: 1.1 }, { die_next_turn_probability: -0.1 }]) {
      const routes = [{ ...response.routes[1], ...invalid }]
      serve(mode === 1 ? { context: { numeric_results: { routes } } } : { ...response, routes })
      await expect(requestOverlayAnalysis(mode, state)).rejects.toThrow('Invalid engine route')
    }
  })

  it.each([0, 1, GATED_MODE])('uses route evidence only for damage and risk in mode %i', async mode => {
    const candidate = { ...response.routes[1], label: '极限斩杀', lethal_probability: 0.99, lethal_verified: true,
      damage_basis: 'estimate', simulated_damage: 0, next_turn_risk: 0.34 }
    const routes = [candidate, { ...response.routes[0], ...exact }]
    serve(mode === 0 ? { routes: routes.map(r => ({ ...r, actions: r.actions.map(description => ({ description })) })) }
      : mode === GATED_MODE ? { ...response, routes } : { context: { numeric_results: { routes } } })
    const data = await requestOverlayAnalysis(mode, state)
    expect(data.routes.map(route => route.lethal_verified)).toEqual([false, false])
    const card = render(RouteCard, { route: data.routes[0], routeIndex: 0 })
    expect(card).toContain('估计伤害 0')
    expect(card).toContain('风险估计分 0.34')
    expect(card).not.toMatch(/斩杀|%/)
    expect(render(RouteRisk, { route: data.routes[0] })).toContain('0.34')
    const other = render(RouteCard, { route: data.routes[1], routeIndex: 1 })
    expect(other).toContain('模拟伤害 5')
    expect(other).not.toContain('斩杀已验真')
    expect(render(RouteRisk, { route: data.routes[1] })).toContain('未知')
  })

  it('only certifies the selected Gate 1 exact line with explicit verification', async () => {
    for (const fields of [exact, {}, { ...exact, lethal_verified: false }, { ...exact, damage_basis: 'estimate' }]) {
      const chosen = { ...response.routes[1], ...fields }
      serve({ ...response, gate: 'gate1', chosen_actions: chosen.actions, lethal_actions: chosen.actions,
        routes: [{ ...response.routes[0], ...exact }, chosen] })
      const data = await requestOverlayAnalysis(GATED_MODE, state)
      expect(data.routes.map(route => route.lethal_verified)).toEqual([fields === exact, false])
      expect(render(GateSummary, { decision: data.decision }).includes('斩杀已验真')).toBe(fields === exact)
    }
  })

  it('treats legacy numbers and invalid evidence as unknown and rejects non-finite anchors', async () => {
    for (const fields of [{}, { damage_basis: 'unknown', simulated_damage: 5, next_turn_risk: 2 }]) {
      serve({ ...response, reason: '斩杀已验真 99%', routes: [{ ...response.routes[1], ...fields }] })
      const data = await requestOverlayAnalysis(GATED_MODE, state)
      const card = render(RouteCard, { route: data.routes[0], routeIndex: 0 })
      expect(card).toContain('伤害未知')
      expect(card).toContain('风险未知')
      expect(render(RouteRisk, { route: data.routes[0] })).toContain('未知')
      expect(render(GateSummary, { decision: data.decision })).not.toMatch(/斩杀已验真|99%/)
    }
    for (const key of ['lethal_probability', 'die_next_turn_probability', 'score']) {
      serve({ ...response, routes: [{ ...response.routes[1], [key]: NaN }] })
      await expect(requestOverlayAnalysis(GATED_MODE, state)).rejects.toThrow('Invalid engine route')
    }
  })
  it('preserves the chosen instance in each route and rejects inconsistent action details', async () => {
    const chosen = { ...response.routes[1], actions: ['手牌第2张 → 对方第1位'] }
    const step = {
      description: chosen.actions[0],
      source_ref: { instance_id: 'a', controller: 'me', zone: 'HAND', position: 2 },
      target_ref: { instance_id: 't', controller: 'opponent', zone: 'PLAY', position: 1 },
    }
    const payload = { ...response, routes: [{ ...chosen, action_details: [step] }] }
    serve(payload)
    const data = await requestOverlayAnalysis(GATED_MODE, state)
    expect(data.routes[0].actions).toEqual([step])
    serve({ ...response, routes: [{ ...chosen, action_details: [{ ...step, description: '另一个目标' }] }] })
    await expect(requestOverlayAnalysis(GATED_MODE, state)).rejects.toThrow(/action/)
  })
  it('waits for a full snapshot if the tracker reply outruns the socket', () => {
    const snapshot = { ...live(), tracker_only: true, state_revision: 3 }
    const reply = { tracker_only: false, state_revision: 4 }
    expect(canAnalyze(trackerSnapshot(snapshot, reply))).toBe(false)
    expect(canAnalyze(trackerSnapshot({ ...snapshot, ...reply }, reply))).toBe(true)
  })
  it.each([
    ['verified_scope', 12345, '版本 12345 · 当前局面在该版本规则范围内'],
    ['unverified_build', null, '版本未知 · 无法核实适用规则'],
    ['unsupported_state', 12345, '版本 12345 · 当前局面超出规则范围'],
    ['awaiting_options', 12345, '版本 12345 · 等待日志提供可选动作'],
  ])('shows live rule scope without asserting lethal for %s', async (status, build, text) => {
    const live_evidence = { status, build }
    serve({ ...response, live_evidence, state_revision: 12, analysis_request_id: 'new' })
    const result = await requestOverlayAnalysis(GATED_MODE, { ...live(), state_revision: 12 }, false, 'new')
    expect(result.decision.live_evidence).toEqual(live_evidence)
    const html = render(GateSummary, { decision: result.decision })
    expect(html).toContain(text)
    expect(html).not.toContain('斩杀已验真')
  })

  it('omits missing, malformed and offline scope evidence', async () => {
    for (const live_evidence of [undefined, { status: 'toString', build: 12345 },
      { status: 'verified_scope', build: null }, { status: 'unsupported_state', build: '12345' }]) {
      serve({ ...response, live_evidence, state_revision: 12, analysis_request_id: 'new' })
      const result = await requestOverlayAnalysis(GATED_MODE, { ...live(), state_revision: 12 }, false, 'new')
      expect(render(GateSummary, { decision: result.decision })).not.toContain('实时规则范围')
    }
    serve({ ...response, live_evidence: { status: 'verified_scope', build: 12345 } })
    const result = await requestOverlayAnalysis(GATED_MODE, state)
    expect(render(GateSummary, { decision: result.decision })).not.toContain('实时规则范围')
  })

  it('renders both evidence lines from the accepted gate response without changing the engine risk', async () => {
    const lines = ['公开出牌 3 张 · 控制倾向', '原型下一抽估计 · 清场 12%']
    serve({ ...response, threat_explanation: lines, state_revision: 12, analysis_request_id: 'new' })
    const result = await requestOverlayAnalysis(GATED_MODE, { ...live(), state_revision: 12 }, false, 'new')
    const html = renderToStaticMarkup(React.createElement(GateSummary, { decision: result.decision }))
    expect(html).toContain(`<div>${lines[0]}</div><div>${lines[1]}</div>`)
    expect(result.anti_lethal.risk).toBe(0.2)
  })

  it('omits incomplete threat evidence and never substitutes tracker alerts', async () => {
    for (const threat_explanation of [undefined, [], ['partial'], ['one', ' '], ['one', false], ['a', 'b', 'c']]) {
      serve({ ...response, threat_explanation, threat_alerts: ['stale'] })
      const result = await requestOverlayAnalysis(GATED_MODE, state)
      const html = renderToStaticMarkup(React.createElement(GateSummary, { decision: result.decision }))
      expect(html).not.toContain('公开出牌威胁估计')
      expect(html).not.toContain('stale')
    }
    const fetch = serve(response)
    await expect(requestOverlayAnalysis(GATED_MODE, { ...state, tracker_only: true })).rejects.toThrow('纯记牌')
    expect(fetch).not.toHaveBeenCalled()
  })

  it('accepts HTTP before the socket echo but rejects another request, match or revision', () => {
    const snapshot = { ...live(), analysis_request_id: 'old', state_revision: 12, match_id: 'game' }
    expect(currentAnalysis(snapshot, snapshot, 'new')).toBe(true)
    expect(currentAnalysis(snapshot, { ...snapshot, analysis_request_id: 'new' }, 'new')).toBe(true)
    for (const change of [{ analysis_request_id: 'other' }, { state_revision: 13 }, { match_id: 'next' },
      { current_player: 'opponent' }, { hero_health: 0 }, { tracker_only: true }, { log_status: undefined }]) {
      expect(currentAnalysis(snapshot, { ...snapshot, ...change }, 'new')).toBe(false)
    }
  })

  it('renders only public tracker counts and the Gate 3 status', () => {
    const source = fs.readFileSync(new URL('../src/main.tsx', import.meta.url), 'utf8')
    expect(source).toContain('aria-label="对局追踪"')
    expect(source).toContain('tracker.own_played_count')
    expect(source).toContain('tracker.opponent_played_count')
    expect(source).toContain('tracker.gate3?.reranked')
    expect(source).not.toContain('tracker.opponent_hand')
    expect(source).not.toContain('tracker.opponent_deck')
  })

  it('types and conditionally renders the live gate summary fields', () => {
    const source = fs.readFileSync(new URL('../src/main.tsx', import.meta.url), 'utf8')
    expect(source).toContain('candidate_coverage?: string | null')
    expect(source).toContain('threat_alerts?: string[]')
    expect(source).toContain('tracker.candidate_coverage &&')
    expect(source).toContain("tracker.gate3.status !== 'not_run'")
    expect(source).not.toContain('candidate_coverage?: number')
  })

  it('posts only the snapshot and options, promotes the actual choice and preserves CVaR and risk', async () => {
    const fetch = serve(response)
    const result = await requestOverlayAnalysis(GATED_MODE, state, true)
    expect(fetch).toHaveBeenCalledOnce()
    const [url, options] = fetch.mock.calls[0]
    expect(url).toBe('http://127.0.0.1:8765/api/llm/analysis/gated')
    expect(options.method).toBe('POST')
    expect(JSON.parse(options.body)).toEqual({ state, strategy: '节奏', kb_context: true })
    expect(result.routes.map(route => route.line_id)).toEqual([1, 0])
    expect(result.routes[0].actions).toEqual([{ description: '攻击' }, { description: '出牌' }])
    expect(result.routes[0].rationale).toBe('CVaR -0.13')
    expect(result.anti_lethal.risk).toBe(0.2)
    expect(result.play_to_outs).toBeUndefined()
    const html = renderToStaticMarkup(React.createElement(GateSummary, { decision: result.decision }))
    for (const text of ['gate3', '风险锚点 cvar', '选中路线 #1', '先破盾', '未降级']) expect(html).toContain(text)
  })

  it.each(['gate1', 'gate2', 'fallback'])('shows %s including zero ID and engine fallback without a second request', async gate => {
    const fetch = serve({ ...response, gate, chosen_line_id: 0, fallback_reason: gate === 'fallback' ? 'timeout' : null,
      routes: [{ ...response.routes[0], actions: ['破盾', '打脸'] }, response.routes[1]],
      chosen_actions: ['破盾', '打脸'], lethal_actions: gate === 'gate1' ? ['破盾', '打脸'] : [] })
    const result = await requestOverlayAnalysis(GATED_MODE, state)
    expect(fetch).toHaveBeenCalledOnce()
    expect(JSON.parse(fetch.mock.calls[0][1].body).kb_context).toBe(false)
    expect(result.degraded).toBe(gate === 'fallback')
    const html = renderToStaticMarkup(React.createElement(GateSummary, { decision: result.decision }))
    expect(html).toContain(gate)
    expect(html).toContain('选中路线 #0')
    expect(html).toContain(gate === 'fallback' ? '已降级 · timeout' : '未降级')
    if (gate === 'gate1') expect(html).toContain('破盾 → 打脸')
  })

  it.each([{ chosen_line_id: 5 }, { gate: 'other' }, { gate: ['gate3'] }, { routes: [response.routes[1], response.routes[1]] },
    { routes: [{ ...response.routes[1], actions: [{}] }] }])('rejects invalid choices instead of inventing a recommendation', async bad => {
    const fetch = serve({ ...response, ...bad })
    await expect(requestOverlayAnalysis(GATED_MODE, state)).rejects.toThrow()
    expect(fetch).toHaveBeenCalledOnce()
  })

  it('rejects mismatched, absent or partial lethal certificates', async () => {
    for (const lethal_actions of [undefined, [], ['攻击'], ['攻击', '出牌'], ['保留法力', '补刀']]) {
      serve({ ...response, gate: 'gate1', chosen_line_id: 0, chosen_actions: ['保留法力'], lethal_actions })
      await expect(requestOverlayAnalysis(GATED_MODE, state)).rejects.toThrow('Unverified lethal')
    }
  })

  it.each([0, 1, GATED_MODE])('requires both freshness stamps in live mode %i', async mode => {
    const current = { ...live(), state_revision: 22 }
    const valid = { ...response, state_revision: 22, analysis_request_id: 'r1' }
    const fetch = serve(valid)
    await requestOverlayAnalysis(mode, current, false, 'r1')
    expect(JSON.parse(fetch.mock.calls[0][1].body).analysis_request_id).toBe('r1')
    for (const bad of [{ state_revision: 20 }, { analysis_request_id: 'r0' }, { state_revision: undefined }]) {
      serve({ ...valid, ...bad })
      await expect(requestOverlayAnalysis(mode, current, false, 'r1')).rejects.toThrow('Stale analysis')
    }
  })

  it.each([0, 1, GATED_MODE])('never submits an ineligible live snapshot in mode %i', async mode => {
    const fetch = serve(response)
    for (const change of [{ current_player: 'unknown' }, { opponent_health: 0 }, { state_revision: undefined }]) {
      await expect(requestOverlayAnalysis(mode, { ...live(), state_revision: 12, ...change })).rejects.toThrow()
    }
    await expect(requestOverlayAnalysis(mode, { ...state, live_tracker: {} })).rejects.toThrow()
    expect(fetch).not.toHaveBeenCalled()
  })

  it('does not retry unavailable gated analysis through another endpoint', async () => {
    const fetch = serve({}, false)
    await expect(requestOverlayAnalysis(GATED_MODE, state)).rejects.toThrow('503')
    expect(fetch).toHaveBeenCalledOnce()
  })

  it.each([0, 1, 2, 3])('preserves legacy mode %i and converts ID-only cards without mutating the snapshot', async mode => {
    const fetch = serve({ routes: [] })
    await requestOverlayAnalysis(mode, state, true)
    const [url, options] = fetch.mock.calls[0]
    expect(url).toBe('http://127.0.0.1:8765' + (mode === 0 ? '/api/analyze' : '/api/llm/analysis/mode'))
    const body = JSON.parse(options.body)
    expect(body.mode).toBe(mode)
    expect(body.state).toEqual({ ...state, hand: [{ card_id: 'A' }] })
    expect(body).not.toHaveProperty('kb_context')
    expect(state.hand).toEqual(['A'])
  })
})
