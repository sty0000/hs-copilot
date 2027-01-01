import React, { useCallback, useEffect, useRef, useState } from 'react'
import { createRoot } from 'react-dom/client'
import { Activity, AlertTriangle, BookOpen, BrainCircuit, Bug, Check, Copy, EyeOff, Gauge, Layers, Library, Minus, PackageOpen, PanelsTopLeft, Plus, Radio, RefreshCw, Settings2, ShieldCheck, SquareArrowUp, Trash2, Upload, X } from 'lucide-react'
import { motion } from 'framer-motion'
import { hasReferenceList, TrackerPanel, TurnStrip, type PublicTracker } from './TrackerPanel'
import { drawScope, useRecentDraws } from './recentDraws'
import { CoachPanel } from './Coach'
import { MatchHistory } from './MatchHistory'
import { notifyTrackerMode, subscribeTrackerMode, trackerModeSnapshot, useTrackerMode } from './TrackerMode'
import { AppMark, StartupDiagnostics } from './StartupDiagnostics'
import { CardSearch } from './CardSearch'
import { useDashboardRead } from './dashboardRead'
import { OverlaySettings, useOverlayPreferences, type PreferenceState, type PreferenceChange } from './OverlaySettings'
import { DeckPreview } from './DeckPreview'
import { callTrackerDebug, notifyTrackerDebug, TrackerDebugPanel, type DebugTransportReply, type DebugTransportRequest } from './TrackerDebug'
import { useReference } from './MatchReference'
import type { ReferenceChange } from './deckReference'
import { canAnalyze, LogHealth, logState, turnPause, type LiveState } from './logHealth'
import './styles.css'
import './theme.css'

declare global { interface Window { hsCopilot?: {
  overlayPreferences?: (change?: PreferenceChange) => Promise<PreferenceState>
  onOverlayPreferences?: (callback: (v: PreferenceState) => void) => () => void
  setAnalysisEnabled: (enabled: boolean) => void
  localHistory: (enabled?: boolean, matchups?: boolean, versions?: boolean, times?: boolean) => Promise<unknown>
  filteredHistory: (filters: Record<string, string>) => Promise<unknown>
  versionHistory: (code: string) => Promise<unknown>
  deckReference: (change?: ReferenceChange) => Promise<unknown>
  trackerDebug?: (request?: DebugTransportRequest) => Promise<DebugTransportReply>
  coachLog: (id: number, data: ArrayBuffer, game: number, serviceId: string, modeEpoch: number) => Promise<unknown>
  cancelCoach: (id: number) => void
  importCards: (body: string) => Promise<{ ok: boolean; result: { imported?: number; detail?: string } }>
  openDashboard: () => void; toggleOverlay: () => void; minimizeOverlay: () => void; closeOverlay: () => void
  onAnalyze: (callback: () => void) => () => void; setIgnoreMouseEvents: (ignore: boolean) => void
  setOverlayWide?: (wide: boolean) => void; onToggleRival?: (callback: () => void) => () => void
} } }

const API = 'http://127.0.0.1:8765'
type ActionRef = { instance_id: string | null; controller: 'me' | 'opponent'; zone: 'HAND' | 'PLAY'; position: number | null }
type RouteStep = { description: string; completed?: boolean; source_ref?: ActionRef; target_ref?: ActionRef }
type Route = {
  label: string; score: number; lethal_probability: number; die_next_turn_probability?: number
  actions: RouteStep[]; sources?: string[]; rationale?: string | string[]
  damage_basis?: 'exact' | 'estimate' | 'unknown'
  simulated_damage?: number | null
  next_turn_risk?: number | null
  lethal_verified?: boolean
}
type GateDecision = {
  gate: keyof typeof gateLabels
  risk_anchor_source: string
  chosen_line_id: number
  reason?: string
  fallback_reason?: string | null
  lethal_actions?: string[]
  lethal_verified?: boolean
  threat_explanation?: string[]
  live_evidence?: { build: number | null; status: keyof typeof liveScopeLabels }
}
type OverlayTracker = PublicTracker & { own_played_count?: number; opponent_played_count?: number; candidate_coverage?: string | null; threat_alerts?: string[]; gate3?: { status?: string; reranked?: boolean } }
type Analysis = { routes: Route[]; anti_lethal: { level: string; risk: number; threat?: number }; decision?: GateDecision; play_to_outs?: { win_probability: number }; analysis?: string | { recommended?: string; tempo?: string; defense?: string }; degraded?: boolean; sources?: string[] }
type Pity = { pity_count: number; pity_limit: number; packs_until_guaranteed: number; next_pack_probability: number; prob_within_5: number; prob_within_10: number; estimate?: string }
type Pack = { id: string; name: string; golden_pack_policy?: string; probabilities: { normal: { epic: Pity; legendary: Pity }; golden?: { epic: Pity; legendary: Pity } }; observed?: { dust: number; rates: Record<string, number> }; luck?: { legendary_delta: number }; openings?: number }

const fallback: Analysis = { routes: [], anti_lethal: { level: 'green', risk: 0 } }
const safeFetch = async (path: string, init?: RequestInit, timeout = 3500) => { const response = await fetch(`${API}${path}`, { ...init, headers: { 'Content-Type': 'application/json', ...init?.headers }, signal: AbortSignal.timeout(timeout) }); if (!response.ok) throw new Error(`${response.status} ${response.statusText}`); return response.json() }
const post = (path: string, body: unknown, timeout?: number) => safeFetch(path, { method: 'POST', body: JSON.stringify(body) }, timeout)
const percent = (value = 0) => `${Math.round(value * 100)}%`

function Badge({ children, tone = 'blue' }: { children: React.ReactNode; tone?: string }) { return <span className={`badge ${tone}`}>{children}</span> }
function estimateScore(value?: number | null) {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0 && value <= 1 ? value : null
}

function damageText({ damage_basis, simulated_damage }: Route) {
  if (!Number.isFinite(simulated_damage)) return '伤害未知'
  if (damage_basis === 'exact') return `模拟伤害 ${simulated_damage}`
  if (damage_basis === 'estimate') return `估计伤害 ${simulated_damage}`
  return '伤害未知'
}

// Leave percentages and lethal certification to structured evidence.
function advice(value: unknown) {
  if (typeof value !== 'string') return undefined
  const compact = value.replace(/\s+/g, '')
  if (/[%％]|lethal_probability|die_next_turn_probability|(?:概率|胜率|风险|probability|chance|risk)(?:约为|约|为|是|is|[:：=])?\d/i.test(compact)) return undefined
  if (/(?:已确认|已验证|已验真|验真|确定|必定|极限|保证)斩杀|斩杀(?:已确认|已验证|已验真|验真通过|确定)/.test(compact)) return undefined
  if (/(?:verified|confirmed|guaranteed|certain)lethal|lethal(?:is)?(?:verified|confirmed|guaranteed|certain)/i.test(compact)) return undefined
  return value
}

export function ModelAdvice({ text }: { text: Analysis['analysis'] }) {
  if (!text) return null
  if (typeof text === 'string') {
    const opinion = advice(text)
    return opinion ? <p><strong>模型意见：</strong>{opinion}</p> : <p>请以路线卡的数值和动作说明为准。</p>
  }
  return <div>
    {advice(text.recommended) && <p><strong>裁判解读：</strong>{text.recommended}</p>}
    {advice(text.tempo) && <p><strong>模型意见 · 节奏：</strong>{text.tempo}</p>}
    {advice(text.defense) && <p><strong>模型意见 · 防守：</strong>{text.defense}</p>}
  </div>
}

export function RouteRisk({ route }: { route?: Route }) {
  const score = estimateScore(route?.next_turn_risk)
  const level = score === null ? '' : score > 0.65 ? 'red' : score > 0.35 ? 'yellow' : 'green'
  return <section className={`risk ${level}`}>
    <div><span className="eyebrow">首选路线 · 下回合风险估计分（0–1）</span><b>{score?.toFixed(2) ?? '未知'}</b></div>
    {score !== null && <><AlertTriangle size={20} /><div className="risk-bar"><i style={{ width: `${score * 100}%` }} /></div></>}
  </section>
}

export function RouteCard({ route, routeIndex, primary, onToggle }: { route: Route; routeIndex: number; primary?: boolean; onToggle: (routeIndex: number, stepIndex: number) => void }) {
  const risk = estimateScore(route.next_turn_risk)
  const rationale = Array.isArray(route.rationale) ? route.rationale.map(advice).filter(Boolean).join(' · ') : advice(route.rationale)
  return <motion.div layout className={`route ${primary ? 'primary' : ''}`}>
    <div className="route-head">
      <Badge tone={primary ? 'gold' : 'blue'}>{primary ? '首选推荐' : advice(route.label) || '备选路线'}</Badge>
      <strong>评估分 {route.score.toFixed(1)}</strong>
    </div>
    <div className="route-actions">{(route.actions || []).map((action, index) => <label className={`step ${action.completed ? 'completed' : ''}`} key={index}><input type="checkbox" checked={!!action.completed} onChange={() => onToggle(routeIndex, index)} /><span>{action.completed ? <Check size={11} /> : index + 1}</span>{action.description}</label>)}</div>
    <div className="route-foot" title="伤害按敌方生命与护甲之和的净减少量计算">
      <span>{damageText(route)}</span>
      <span>下回合{risk === null ? '风险未知' : `风险估计分 ${risk.toFixed(2)}`}</span>
    </div>
    {rationale && <p className="muted">{rationale}</p>}
  </motion.div>
}
function PityLine({ title, value }: { title: string; value?: Pity }) { if (!value) return <p className="muted">{title}：等待本地统计</p>; const progress = Math.min(100, value.pity_count / Math.max(1, value.pity_limit) * 100); return <div className="pity-line"><div><strong>{title}</strong><span>下一包 {percent(value.next_pack_probability)} · 剩余 {value.packs_until_guaranteed}</span></div><div className="progress"><i style={{ width: `${progress}%` }} /></div><small>未来 5 / 10 包：{percent(value.prob_within_5)} / {percent(value.prob_within_10)} · {value.estimate || '均值校准估算'}</small></div> }

export const GATED_MODE = 4
const gateLabels = { gate1: '引擎选路', gate2: '引擎选路', gate3: '模型复核', fallback: '引擎接管' }

type GatedResponse = GateDecision & {
  chosen_actions?: string[]
  routes: (Omit<Route, 'actions'> & { line_id: number; actions: string[]; action_details?: RouteStep[]; risk?: { cvar: number } })[]
}

function routeSteps(route: { actions: string[]; action_details?: RouteStep[] }): RouteStep[] {
  const details = route.action_details
  if (details === undefined) return route.actions.map(description => ({ description }))
  if (!Array.isArray(details) || details.length !== route.actions.length
      || details.some((step, i) => step?.description !== route.actions[i])) {
    throw new Error('Inconsistent action details')
  }
  return details
}

function validateAnchors(route: Route | GatedResponse['routes'][number], requireRisk = true) {
  if (!Number.isFinite(route.score) || estimateScore(route.lethal_probability) === null
      || ((requireRisk || route.die_next_turn_probability !== undefined) && estimateScore(route.die_next_turn_probability) === null)) {
    throw new Error('Invalid engine route')
  }
}

const liveScopeLabels = {
  verified_scope: '当前局面在该版本规则范围内',
  unverified_build: '无法核实适用规则',
  unsupported_state: '当前局面超出规则范围',
  awaiting_options: '等待日志提供可选动作',
}

function liveScopeText(evidence: GateDecision['live_evidence']) {
  if (!evidence) return
  const { build, status } = evidence
  if (typeof status !== 'string' || !Object.prototype.hasOwnProperty.call(liveScopeLabels, status)) return
  if (build === null ? status === 'verified_scope' : !Number.isSafeInteger(build) || build <= 0) return
  return [build === null ? '版本未知' : `版本 ${build}`, liveScopeLabels[status]].join(' · ')
}

function gatedResult(result: GatedResponse, live: boolean): Analysis {
  const { gate, chosen_line_id, risk_anchor_source, fallback_reason, reason } = result
  if (typeof gate !== 'string' || !Object.prototype.hasOwnProperty.call(gateLabels, gate)
      || !Number.isInteger(chosen_line_id) || chosen_line_id < 0
      || typeof risk_anchor_source !== 'string' || !Array.isArray(result.routes)) {
    throw new Error('Invalid gate decision')
  }
  const selected = result.routes.find(route => route.line_id === chosen_line_id)
  if (!selected || new Set(result.routes.map(route => route.line_id)).size !== result.routes.length) {
    throw new Error('Invalid route selection')
  }
  if (gate === 'gate1') {
    const same = (steps: unknown) => Array.isArray(steps) && steps.length > 0
      && steps.length === selected.actions.length
      && steps.every((step, i) => typeof step === 'string' && step.trim() && step === selected.actions[i])
    if (!same(result.lethal_actions) || !same(result.chosen_actions)) throw new Error('Unverified lethal sequence')
  }
  const verified = gate === 'gate1' && selected.lethal_verified === true
    && selected.damage_basis === 'exact' && Number.isFinite(selected.simulated_damage)
  const routes = [selected, ...result.routes.filter(route => route !== selected)].map(route => {
    validateAnchors(route)
    if (!Number.isInteger(route.line_id) || route.line_id < 0 || typeof route.label !== 'string'
        || !Array.isArray(route.actions) || route.actions.some(action => typeof action !== 'string')) {
      throw new Error('Invalid engine route')
    }
    return {
      ...route,
      lethal_verified: route === selected && verified,
      actions: routeSteps(route),
      rationale: route.risk && Number.isFinite(route.risk.cvar) ? `CVaR ${route.risk.cvar.toFixed(2)}` : undefined,
    }
  })
  const risk = selected.die_next_turn_probability!
  return {
    routes, sources: [gate, risk_anchor_source],
    decision: {
      gate, chosen_line_id, risk_anchor_source,
      threat_explanation: result.threat_explanation,
      live_evidence: live ? result.live_evidence : undefined,
      lethal_verified: verified,
      reason: advice(reason),
      fallback_reason: advice(fallback_reason),
      lethal_actions: gate === 'gate1' && Array.isArray(result.lethal_actions)
        ? result.lethal_actions.filter(action => typeof action === 'string') : undefined,
    },
    degraded: gate === 'fallback',
    anti_lethal: { risk, level: risk > 0.65 ? 'red' : risk > 0.35 ? 'yellow' : 'green' },
  }
}

export async function requestOverlayAnalysis(mode: number, state: Record<string, unknown>, kbContext = false,
    requestId: string = crypto.randomUUID()): Promise<Analysis> {
  if (state.tracker_only) throw new Error("纯记牌模式已停用分析")
  const live = ['state_revision', 'log_status', 'tracker_only', 'live_tracker', 'completed_steps', 'analysis_request_id']
    .some(field => field in state)
  if (live && !canAnalyze(state)) throw new Error('实时局面不可分析，请刷新')
  const stamp = live ? { analysis_request_id: requestId } : {}
  const validate = (result: any) => {
    if (live && (result?.state_revision !== state.state_revision || result?.analysis_request_id !== requestId)) {
      throw new Error('Stale analysis')
    }
  }
  if (mode === GATED_MODE) {
    // Let the backend finish its 5.5 s Gate 3 timeout and return the engine fallback.
    const result = await post('/api/llm/analysis/gated', { ...stamp, state, strategy: '节奏', kb_context: kbContext }, 10000)
    validate(result)
    return gatedResult(result, live)
  }
  // The state stream sends card IDs while the legacy endpoints require card objects.
  const cards = { ...state }
  for (const field of ['hand', 'board', 'opponent_board']) {
    const items = state[field]
    if (Array.isArray(items)) cards[field] = items.map(item => typeof item === 'string' ? { card_id: item } : item)
  }
  const result = await post(mode === 0 ? '/api/analyze' : '/api/llm/analysis/mode', { ...stamp, state: cards, mode, notes: '', strategy: '节奏' })
  validate(result)
  if (mode === 0) {
    const routes = result.routes.map((route: Route) => {
      validateAnchors(route)
      return { ...route, lethal_verified: false }
    })
    return { ...result, routes, decision: undefined }
  }
  const numeric = result.context?.numeric_results
  return {
    routes: numeric?.routes?.map((route: GatedResponse['routes'][number]) => {
      validateAnchors(route, false)
      return { ...route, actions: routeSteps(route), lethal_verified: false }
    }) || [],
    anti_lethal: numeric?.anti_lethal || fallback.anti_lethal,
    play_to_outs: { win_probability: numeric?.outs_probability },
    analysis: result.analysis, degraded: result.degraded, sources: result.sources || [],
  }
}

export function GateSummary({ decision }: { decision: GateDecision }) {
  const { gate, risk_anchor_source, chosen_line_id, reason, fallback_reason, lethal_actions } = decision
  const lines = decision.threat_explanation
  const scope = liveScopeText(decision.live_evidence)
  const showThreat = Array.isArray(lines) && lines.length === 2
    && lines.every(line => typeof line === 'string' && line.trim())
  return <section className="llm-analysis" aria-label="门控结果" role="status">
    <Badge>{gate} · {gate === 'gate1' && decision.lethal_verified ? '斩杀已验真' : gateLabels[gate]}</Badge>{' '}
    {gate === 'fallback'
      ? <Badge tone="gold">已降级 · {fallback_reason || '模型不可用'}</Badge>
      : <Badge tone="green">未降级</Badge>}
    <p><span title="risk_anchor_source">风险锚点 {risk_anchor_source}</span> · <span title="chosen_line_id">选中路线 #{chosen_line_id}</span></p>
    {scope && <p aria-label="实时规则范围">{scope}</p>}
    {showThreat && <div aria-label="公开出牌威胁估计"><div>{lines[0]}</div><div>{lines[1]}</div></div>}
    {gate === 'gate3' && reason && <ModelAdvice text={reason} />}
    {!!lethal_actions?.length && <p>选中动作 · {lethal_actions.join(' → ')}</p>}
  </section>
}

type LiveStamp = LiveState & { analysis_request_id?: string | null; match_id?: string }

export function trackerSnapshot(snapshot: LiveStamp, reply: { tracker_only: boolean; state_revision: number }) {
  // A mode acknowledgement has no board or active player for its revision.
  return { ...snapshot, tracker_only: reply.tracker_only, state_revision: reply.state_revision,
    current_player: reply.state_revision === snapshot.state_revision ? snapshot.current_player : 'unknown',
    analysis_request_id: null }
}

export function currentAnalysis(snapshot: LiveStamp, latest: LiveStamp, token: string) {
  // HTTP can complete before the WebSocket echoes the new request ID. Reject
  // a third ID because another client has already superseded this request.
  return canAnalyze(latest) && snapshot.match_id === latest.match_id && snapshot.state_revision === latest.state_revision
    && (latest.analysis_request_id === snapshot.analysis_request_id || latest.analysis_request_id === token)
}

const publicCount = (n?: number | null) => typeof n === 'number' && Number.isSafeInteger(n) && n >= 0 ? n : '—'

export function hasTrackerSnapshot(tracker?: OverlayTracker) {
  if (tracker?.has_snapshot !== undefined) return tracker.has_snapshot === true
  // Older services send zero played counts and an empty zone object even before a game.
  return tracker?.zone_counts?.own_hand != null || tracker?.elapsed_seconds != null ||
    (tracker?.own_played_count ?? 0) > 0 || (tracker?.opponent_played_count ?? 0) > 0
}

export function TrackerRow({ tracker, live, ready, rival, selectRival, locked }: {
  tracker: OverlayTracker; live: boolean; ready: boolean
  rival?: boolean; selectRival?: (show: boolean) => void; locked?: boolean
}) {
  const counts = tracker.zone_counts
  const snapshot = counts || tracker.own_played_count != null || tracker.opponent_played_count != null
  function side(name: string, hand?: number | null, deck?: number | null, played?: number | null) {
    const opponent = name === '对手'
    const action = opponent ? '查看对手公开出牌' : hasReferenceList(tracker) ? '查看己方参考牌表' : '查看己方剩余牌表'
    const interactive = live && !!selectRival
    return <section aria-label={name} data-active={interactive && !!rival === opponent || undefined}>
      <b>{name}</b>
      <dl>
        <div><dt><span>手牌</span><Copy aria-hidden="true" /></dt><dd>{publicCount(hand)}</dd></div>
        <div><dt><span>牌库</span><Layers aria-hidden="true" /></dt><dd>{publicCount(deck)}</dd></div>
        <div><dt><span>已打出</span><SquareArrowUp aria-hidden="true" /></dt><dd>{publicCount(played)}</dd></div>
      </dl>
      {interactive && <button type="button" disabled={locked} aria-pressed={!!rival === opponent}
        aria-label={action} title={`${action} · 手牌 / 牌库 / 已打出`}
        onClick={e => {
          e.currentTarget.closest('main')?.scrollTo(0, 0)
          selectRival(opponent)
        }} />}
    </section>
  }
  return <section className="tracker-row" aria-label="对局追踪">
    {!live && <small className="snapshot-label">{snapshot ? '上次快照' : '待同步'}</small>}
    <section className="zone-counts" aria-label="双方数量">
      {side('己方', counts?.own_hand, counts?.own_deck, tracker.own_played_count)}
      {side('对手', counts?.opponent_hand, counts?.opponent_deck, tracker.opponent_played_count)}
    </section>
    {live && ready && tracker.candidate_coverage && <div><span className="eyebrow">候选覆盖</span><strong>{tracker.candidate_coverage}</strong></div>}
    {live && ready && tracker.gate3?.status && tracker.gate3.status !== 'not_run' && <div><span className="eyebrow">Gate 3</span><strong>{tracker.gate3?.reranked ? '已重排' : tracker.gate3?.status}</strong></div>}
  </section>
}

export function Overlay() {
  const preferences = useOverlayPreferences()
  const [debugBusy, setDebugBusy] = useState(false)
  const [debugMarking, setDebugMarking] = useState(false)
  const [debugJustMarked, setDebugJustMarked] = useState(false)
  const [debugError, setDebugError] = useState<string | null>(null)
  const debugBusyRef = useRef(false)
  const debugMarkingRef = useRef(false)
  const mountedRef = useRef(true)
  const resetLastRaw = useRef<() => void>(() => {})
  const debugTimers = useRef<{ toast?: number; err?: number }>({})
  const [analysis, setAnalysis] = useState(fallback), [state, setState] = useState<any>({ turn: 1, mana: 1, completed_steps: [] }), [mode, setMode] = useState(0), [online, setOnline] = useState(false), [arenaText, setArenaText] = useState(''), [arenaPicks, setArenaPicks] = useState<any[]>([]), [packOpen, setPackOpen] = useState(false), [packType, setPackType] = useState('standard'), [pack, setPack] = useState<Pack | null>(null), [scanCandidates, setScanCandidates] = useState<any[]>([]), [message, setMessage] = useState('离线默认值；连接本机服务后显示实时数据')
  const fileInput = useRef<HTMLInputElement>(null)
  const stateRef = useRef(state)
  const onlineRef = useRef(false)
  const modeRef = useRef(mode)
  const lastRequest = useRef(0)
  const displayedRequest = useRef<string | null>(null)
  const switchingRef = useRef(false)
  const refreshSocket = useRef<() => void>(() => {})
  const [switching, setSwitching] = useState(false)
  const [switchError, setSwitchError] = useState(false)
  const pure = !!state.tracker_only || switching || !online
  const switchTracker = async (enabled: boolean) => {
    if (switchingRef.current) return
    switchingRef.current = true
    setSwitching(true)
    setSwitchError(false)
    lastRequest.current++
    displayedRequest.current = null
    setAnalysis(fallback)
    setArenaPicks([])
    setMessage('点击重新分析或按 Alt+A')
    try {
      const result = trackerModeSnapshot(await post('/api/tracker/mode', { enabled }))
      if (result.tracker_only !== enabled) throw new Error()
    } catch {
      setSwitchError(true)
    } finally {
      refreshSocket.current()
      notifyTrackerMode()
      switchingRef.current = false
      setSwitching(false)
    }
  }
  const showDebugError = (msg: string) => {
    if (!mountedRef.current) return
    setDebugError(msg)
    if (typeof window !== 'undefined') {
      window.clearTimeout(debugTimers.current.err)
      debugTimers.current.err = window.setTimeout(() => {
        if (mountedRef.current) setDebugError(null)
      }, 4000)
    }
  }
  const toggleDebug = async () => {
    if (!onlineRef.current || debugBusyRef.current || debugMarkingRef.current) return
    debugBusyRef.current = true
    setDebugBusy(true)
    setDebugError(null)
    try {
      const reply = await callTrackerDebug(API, { action: 'toggle', enabled: !stateRef.current.debug_logging })
      if (!mountedRef.current) return
      if (!reply.ok || typeof reply.result?.enabled !== 'boolean') {
        const detail = typeof reply.result?.detail === 'string' && reply.result.detail.trim()
          ? reply.result.detail : '切换 Debug 开关失败，请确认本机服务在线'
        showDebugError(detail)
        return
      }
      const enabled = reply.result.enabled
      resetLastRaw.current()
      stateRef.current = { ...stateRef.current, debug_logging: enabled }
      setState((current: any) => ({ ...current, debug_logging: enabled }))
      notifyTrackerDebug()
    } catch {
      showDebugError('切换 Debug 开关失败，请确认本机服务在线')
    } finally {
      debugBusyRef.current = false
      if (mountedRef.current) setDebugBusy(false)
    }
  }
  const markDebugMismatch = async () => {
    if (!onlineRef.current || debugMarkingRef.current || debugBusyRef.current || !stateRef.current.debug_logging) return
    debugMarkingRef.current = true
    setDebugMarking(true)
    setDebugError(null)
    try {
      const reply = await callTrackerDebug(API, { action: 'mark', category: 'other', note: '' })
      if (!mountedRef.current) return
      if (!reply.ok) {
        const detail = typeof reply.result?.detail === 'string' && reply.result.detail.trim()
          ? reply.result.detail : '记录异常失败，请确认 Debug 开关已开启'
        showDebugError(detail)
        return
      }
      setDebugJustMarked(true)
      notifyTrackerDebug()
      if (typeof window !== 'undefined') {
        window.clearTimeout(debugTimers.current.toast)
        debugTimers.current.toast = window.setTimeout(() => {
          if (mountedRef.current) setDebugJustMarked(false)
        }, 2000)
      }
    } catch {
      showDebugError('记录异常失败，请确认本机服务在线')
    } finally {
      debugMarkingRef.current = false
      if (mountedRef.current) setDebugMarking(false)
    }
  }
  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
      if (typeof window !== 'undefined') {
        window.clearTimeout(debugTimers.current.toast)
        window.clearTimeout(debugTimers.current.err)
      }
    }
  }, [])
  const [kbContext, setKbContext] = useState(false)
  const kbRef = useRef(false)
  const loadPack = useCallback(async () => { try { const response = await safeFetch(`/api/packs/stats?pack_type_id=${encodeURIComponent(packType)}`); setPack(response.packs?.[0] || null) } catch { setPack(null) } }, [packType])
  const runAnalysis = useCallback(async () => {
    if (!onlineRef.current || switchingRef.current || !canAnalyze(stateRef.current)) return
    const requestId = ++lastRequest.current
    const token = crypto.randomUUID()
    const snapshot = stateRef.current
    displayedRequest.current = null
    setAnalysis(fallback)
    try {
      const result = await requestOverlayAnalysis(modeRef.current, snapshot, kbRef.current, token)
      if (requestId !== lastRequest.current || !onlineRef.current
          || !currentAnalysis(snapshot, stateRef.current, token)) return
      displayedRequest.current = token
      setAnalysis(result)
      setMessage(result.decision?.gate === 'fallback' ? '模型复核不可用，已保留引擎推荐' : '已连接本机分析服务')
    } catch {
      if (requestId !== lastRequest.current) return
      setAnalysis(fallback)
      setMessage('分析请求失败，已停用路线建议与模拟数值')
    }
  }, [])
  const selectMode = (next: number, withKb = kbRef.current) => {
    lastRequest.current++
    displayedRequest.current = null
    modeRef.current = next
    kbRef.current = withKb
    setMode(next)
    setKbContext(withKb)
    setAnalysis(fallback)
    setMessage('设置已更新，点击重新分析或按 Alt+A')
  }
  useEffect(() => {
    let socket: WebSocket | undefined
    let reconnectTimer: number | undefined
    let heartbeatTimer: number | undefined
    let disposed = false
    let firstLive = true
    const accept = (next: typeof state, connected: boolean) => {
      if (disposed) return
      // Ignore older frames from this service even when reconnecting.
      if (connected && next.service_id === stateRef.current.service_id &&
          (next.state_revision < stateRef.current.state_revision || next.mode_epoch < stateRef.current.mode_epoch)) return
      if (!connected || !canAnalyze(next) || next.match_id !== stateRef.current.match_id
          || next.state_revision !== stateRef.current.state_revision
          || (displayedRequest.current && next.analysis_request_id !== displayedRequest.current)) {
        displayedRequest.current = null
        lastRequest.current++
        setAnalysis(fallback)
        setMessage('点击重新分析或按 Alt+A')
      }
      if (!connected || next.tracker_only || next.mode_epoch !== stateRef.current.mode_epoch) {
        setArenaPicks([])
      }
      stateRef.current = next
      onlineRef.current = connected
      setState(next)
      setOnline(connected)
      if (firstLive && connected && !switchingRef.current && canAnalyze(next)) {
        firstLive = false
        if (modeRef.current === 0) void runAnalysis()
      }
    }
    const connect = () => {
      if (disposed) return
      const disconnect = () => {
        if (disposed || reconnectTimer !== undefined) return
        window.clearTimeout(heartbeatTimer)
        const current = stateRef.current
        accept({ ...current, log_status: { ...current.log_status, connected: false } }, false)
        reconnectTimer = window.setTimeout(connect, 3000)
        socket?.close()
      }
      reconnectTimer = undefined
      try {
        // Full snapshots follow the log consumer, with a one-second fallback heartbeat.
        const ws = socket = new WebSocket('ws://127.0.0.1:8765/ws/events')
        const armWatchdog = () => {
          window.clearTimeout(heartbeatTimer)
          heartbeatTimer = window.setTimeout(disconnect, 3000)
        }
        armWatchdog()
        let lastRaw = ''
        resetLastRaw.current = () => { lastRaw = '' }
        ws.onmessage = event => {
          if (disposed || socket !== ws || reconnectTimer !== undefined) return
          try {
            if (typeof event.data === 'string' && event.data === lastRaw && onlineRef.current) {
              armWatchdog()
              return
            }
            const next = JSON.parse(event.data)
            trackerModeSnapshot(next)
            lastRaw = typeof event.data === 'string' ? event.data : ''
            accept(next, true)
            armWatchdog()
          } catch { disconnect() }
        }
        ws.onerror = ws.onclose = () => { if (socket === ws) disconnect() }
      } catch { disconnect() }
    }
    connect()
    // A cross-window signal may revoke permission, but only a new
    // backend snapshot can restore it.
    refreshSocket.current = () => {
      if (disposed) return
      const old = socket
      socket = undefined
      window.clearTimeout(heartbeatTimer)
      window.clearTimeout(reconnectTimer)
      reconnectTimer = undefined
      old?.close()
      accept(stateRef.current, false)
      window.hsCopilot?.setAnalysisEnabled?.(false)
      connect()
    }
    const unsubscribeMode = subscribeTrackerMode(refreshSocket.current)
    const unsub = window.hsCopilot?.onAnalyze(() => { void runAnalysis() })
    return () => {
      disposed = true
      refreshSocket.current = () => {}
      onlineRef.current = false
      lastRequest.current++
      window.clearTimeout(reconnectTimer)
      window.clearTimeout(heartbeatTimer)
      socket?.close()
      unsubscribeMode()
      unsub?.()
    }
  }, [runAnalysis])
  useEffect(() => { if (packOpen || state.game_mode === 'pack_opening') void loadPack() }, [packOpen, state.game_mode, loadPack])
  const toggleStep = (routeIndex: number, stepIndex: number) => setAnalysis(current => ({ ...current, routes: current.routes.map((route, ri) => ({ ...route, actions: route.actions.map((action, si) => ri === routeIndex && si === stepIndex ? { ...action, completed: !action.completed } : action) })) }))
  const suggestArena = async () => {
    const { mode_epoch, service_id } = stateRef.current
    const allowed = () => onlineRef.current && !switchingRef.current && !stateRef.current.tracker_only &&
      mode_epoch === stateRef.current.mode_epoch && service_id === stateRef.current.service_id
    if (!allowed()) return
    const names = arenaText.split(/[,，\n]/).map(name => name.trim()).filter(Boolean).slice(0, 3)
    if (names.length !== 3) return setMessage('竞技场评分需要恰好三张候选牌')
    try {
      const choices = (await Promise.all(names.map((name, index) =>
        safeFetch(`/api/arena/fuzzy?q=${encodeURIComponent(name)}&roi=${['left', 'center', 'right'][index]}&limit=1`)
      ))).flatMap((item: any) => item.cards || [])
      if (!allowed()) return
      const result = await post('/api/arena/score', { cards: choices, picked: [], phase: 'early' })
      if (allowed()) setArenaPicks(result.picks || [])
    } catch {
      if (!allowed()) return
      setArenaPicks([])
      setMessage('竞技场评分不可用')
    }
  }
  const recordPack = async (pulls: { rarity: string; golden?: boolean }[]) => { try { await post('/api/packs/open', { pack_type_id: packType, pulls }); await loadPack(); setScanCandidates([]); setMessage('开包速记已保存') } catch { setMessage('开包速记需连接本机服务') } }
  const scanFile = async (file?: File) => { if (!file) return; const data = await new Promise<string>((resolve, reject) => { const reader = new FileReader(); reader.onload = () => resolve(String(reader.result)); reader.onerror = reject; reader.readAsDataURL(file) }); try { const result = await post('/api/packs/scan-roi', { image: data }); setScanCandidates((result.candidates || []).map((candidate: any) => ({ ...candidate, rarity: candidate.result?.rarity || 'common', golden: !!candidate.result?.golden }))); setMessage('已完成只读 ROI 识别，请确认后记包') } catch { setMessage('ROI 识别失败；请使用本地开包局部图片') } }
  const recordScan = () => recordPack(Array.from({ length: 5 }, (_, index) => ({ rarity: scanCandidates[index]?.rarity || 'common', golden: !!scanCandidates[index]?.golden })))
  const ready = online && !pure && canAnalyze(state)
  const now = Date.now()
  const gameOver = state.game_over ?? state.log_status?.ended
  const live = online && !gameOver && logState(state.log_status, now) === 'live'
  useEffect(() => {
    window.hsCopilot?.setAnalysisEnabled?.(ready)
    return () => window.hsCopilot?.setAnalysisEnabled?.(false)
  }, [ready])
  const pause = online && !pure && live && turnPause(state)
  const tracker: OverlayTracker = state.live_tracker || {}
  const showTracker = hasTrackerSnapshot(tracker)
  const glance = live && showTracker && state.tracker_only === true && !switching
  const scope = drawScope(live, state.service_id, state.match_id, tracker.draw_epoch)
  const railScope = glance ? scope : undefined
  const [rivalScope, setRivalScope] = useState<string>()
  const rival = !!railScope && railScope === rivalScope
  useEffect(() => { setRivalScope(undefined) }, [railScope])
  const [dualRail, setDualRail] = useState(() => {
    try { return localStorage.getItem('hs-copilot.dual-rail.v1') === 'on' } catch { return false }
  })
  const toggleDualRail = () => setDualRail(prev => {
    const next = !prev
    try { localStorage.setItem('hs-copilot.dual-rail.v1', next ? 'on' : 'off') } catch { /* ignore */ }
    return next
  })
  useEffect(() => {
    window.hsCopilot?.setOverlayWide?.(Boolean(dualRail && glance))
  }, [dualRail, glance])
  useEffect(() => {
    return window.hsCopilot?.onToggleRival?.(() => {
      if (railScope) setRivalScope(prev => prev === railScope ? undefined : railScope)
    })
  }, [railScope])
  const draws = useRecentDraws(scope, tracker.recent_draws)
  const { reference, failed } = useReference(live && state.tracker_only && tracker.manual_reference, state)
  const packVisible = packOpen || state.game_mode === 'pack_opening', probabilities = pack?.golden_pack_policy === 'all_golden' ? pack?.probabilities?.golden : pack?.probabilities?.normal
  const modeSelector = <div className="mode-select">
    <span className="eyebrow">分析模式</span>
    {['纯非 LLM', '本地模型', '混合', '博弈', 'CVaR 门控'].map((label, index) =>
      <button key={label} className={mode === index ? 'selected' : ''} aria-pressed={mode === index}
        onClick={() => { if (index !== mode) selectMode(index) }}>{index} · {label}</button>)}
    {mode === GATED_MODE && <label className="check-row">
      <input type="checkbox" checked={kbContext} onChange={event => selectMode(mode, event.target.checked)} />
      Gate 3 参考本地知识库（最多 3 条）
    </label>}
    <button className="refresh" disabled={!ready} onClick={() => void runAnalysis()}>重新分析</button>
  </div>
  const overlayAnalysis = <>{state.completed_steps?.length > 0 && <section className="completed-steps"><span className="eyebrow">真机步序进度</span>{state.completed_steps.map((step: string, index: number) => <div key={`${step}-${index}`}><Check size={12} /> {step}</div>)}</section>}{mode === GATED_MODE && analysis.decision && <GateSummary decision={analysis.decision} />}{mode > 0 && analysis.analysis && <section className="llm-analysis"><ModelAdvice text={analysis.analysis} />{analysis.degraded && <Badge tone="gold">已降级为本地/纯算法</Badge>}</section>}</>
  const showDebugStrip = online && !!state.debug_logging && !preferences?.locked
  return <main className="overlay" data-locked={preferences?.locked || undefined} data-glance={glance || undefined}
    data-dual={Boolean(dualRail && glance) || undefined}
    data-debug={showDebugStrip || undefined}
    style={{ '--tracker-size': (preferences?.font ?? 12) + 'px' } as React.CSSProperties}
    onMouseEnter={() => window.hsCopilot?.setIgnoreMouseEvents(false)}
    onMouseLeave={() => window.hsCopilot?.setIgnoreMouseEvents(true)}>
    <header className="overlay-titlebar">
      <div className="brand"><AppMark size={18} /><span>{preferences?.locked ? '穿透锁 · Alt+L' : 'HS Copilot'}</span></div>
      <div className="header-icons">
        {glance && <button onClick={toggleDualRail} title={dualRail ? '切换单栏悬浮窗' : '切换双侧并排悬浮窗'}
          aria-label={dualRail ? '切换单栏悬浮窗' : '切换双侧并排悬浮窗'} aria-pressed={dualRail}>
          <PanelsTopLeft size={15} />
        </button>}
        {online && <button className={state.debug_logging ? 'debug-active' : undefined} disabled={debugBusy || debugMarking}
          onClick={() => void toggleDebug()}
          title={state.debug_logging ? '关闭记牌 Debug 日志' : '开启记牌 Debug 日志（对不上时自动/手动记录）'}
          aria-label={state.debug_logging ? '关闭记牌 Debug 日志' : '开启记牌 Debug 日志'}
          aria-pressed={!!state.debug_logging}>
          <Bug size={15} />
        </button>}
        <button onClick={() => setPackOpen(value => !value)} title="开包保底" aria-label="开包保底"
          aria-expanded={packVisible}><PackageOpen size={15} /></button>
        <button onClick={() => window.hsCopilot?.openDashboard()} aria-label="打开控制台" title="打开控制台">
          <Settings2 size={15} />
        </button>
        <div className="window-controls" aria-label="悬浮窗控制">
          <button onClick={() => window.hsCopilot?.minimizeOverlay()} title="最小化悬浮窗" aria-label="最小化悬浮窗">
            <Minus size={15} />
          </button>
          <button onClick={() => window.hsCopilot?.toggleOverlay()} title="隐藏悬浮窗 · Alt+H" aria-label="隐藏悬浮窗">
            <EyeOff size={14} />
          </button>
          <button className="close-overlay" onClick={() => window.hsCopilot?.closeOverlay()} title="关闭悬浮窗" aria-label="关闭悬浮窗">
            <X size={15} />
          </button>
        </div>
      </div>
      <div className="session-strip">
        <LogHealth online={online} logs={state.log_status} gameOver={gameOver} pure={pure} compact={glance} now={now} />
        <label className="tracker-switch" title="开启后停用模型、战术建议和自动复盘，仅本次服务有效">
          <input type="checkbox" checked={!!state.tracker_only} disabled={switching || !online}
            aria-label={glance ? '纯记牌模式' : undefined} onChange={e => void switchTracker(e.target.checked)} />
          {switching ? '切换中…' : glance ? '纯记牌' : '纯记牌模式'}
        </label>
      </div>
      {showDebugStrip && <div className="debug-strip" aria-label="Debug 异常抓拍栏">
        <span>Debug 已开启 · 对不上可点右侧抓拍</span>
        <button type="button" className="debug-mark-btn" disabled={debugMarking || debugBusy}
          title="立刻抓拍当前局面、牌库诊断与最近日志到 debug_logs/"
          aria-label="记录当前对不上"
          onClick={() => void markDebugMismatch()}>
          {debugMarking ? '记录中…' : debugJustMarked ? '已记录' : '记异常'}
        </button>
      </div>}
    </header>
    {switchError && <div role="alert" className="notice">切换失败，请确认服务状态</div>}
    {debugError && <div role="alert" className="notice">{debugError}</div>}
    {showTracker && <div className="tracker-pinned">
      <TrackerRow tracker={tracker} live={live} ready={ready} rival={rival} locked={preferences?.locked}
        selectRival={railScope ? show => setRivalScope(show ? railScope : undefined) : undefined} />
      {pure && <TurnStrip turn={state.turn} live={live} tracker={tracker} />}
    </div>}
    {ready && <div className="notice">{message}</div>}
    {pause && <div className="notice" role="status">{pause}</div>}
    {ready && overlayAnalysis}
    {ready && analysis !== fallback && <RouteRisk route={analysis.routes[0]} />}
    {!pure && modeSelector}
    {showTracker && <TrackerPanel tracker={tracker} turn={state.turn} live={live} reference={reference} referenceFailed={failed}
      draws={draws} pinned={pure} glance={glance} rival={rival} dualRail={dualRail}
      playScope={JSON.stringify([state.service_id, state.match_id, tracker.draw_epoch])}
      snapshot={JSON.stringify([state.service_id, state.state_revision, preferences?.locked])} />}
    {!pure && <section className="state-row"><div className="mana"><span className="eyebrow">法力</span><strong>{live ? publicCount(state.mana) : '—'}</strong></div><div><span className="eyebrow">翻盘估计分（0–1）</span><strong>{ready ? estimateScore(analysis.play_to_outs?.win_probability)?.toFixed(2) ?? '未知' : '—'}</strong></div></section>}
    {packVisible && <section className="pack-panel"><div className="card-title"><PackageOpen /> 开包保底 <select value={packType} onChange={event => setPackType(event.target.value)}><option value="standard">标准卡包</option><option value="golden">金色卡包</option></select><button onClick={() => void loadPack()}><RefreshCw size={13} /></button></div><PityLine title="下一包史诗" value={probabilities?.epic} /><PityLine title="下一包传说" value={probabilities?.legendary} /><input ref={fileInput} className="file-input" type="file" accept="image/png,image/jpeg,image/webp" onChange={event => void scanFile(event.target.files?.[0])} /><div className="button-row"><button onClick={() => fileInput.current?.click()}><Upload size={13} /> ROI 扫一包</button><button onClick={() => void recordPack([{ rarity: 'common' }, { rarity: 'common' }, { rarity: 'common' }, { rarity: 'common' }, { rarity: 'rare' }])}>4白1蓝</button><button onClick={() => void recordPack([{ rarity: 'epic' }, ...Array.from({ length: 4 }, () => ({ rarity: 'common' }))])}>1紫4白</button><button onClick={() => void recordPack([{ rarity: 'legendary' }, ...Array.from({ length: 4 }, () => ({ rarity: 'common' }))])}>1橙4白</button></div>{scanCandidates.length > 0 && <div className="scan-results">{scanCandidates.map((candidate, index) => <label key={index}>槽位 {index + 1}：<select value={candidate.rarity} onChange={event => setScanCandidates(items => items.map((item, itemIndex) => itemIndex === index ? { ...item, rarity: event.target.value } : item))}><option value="common">普通</option><option value="rare">稀有</option><option value="epic">史诗</option><option value="legendary">传说</option></select><label><input type="checkbox" checked={!!candidate.golden} onChange={event => setScanCandidates(items => items.map((item, itemIndex) => itemIndex === index ? { ...item, golden: event.target.checked } : item))} /> 金色</label></label>)}<button onClick={() => void recordScan()}>确认并记包</button></div>}</section>}
    {!pure && <>
    <section className="section-title"><div><span className="eyebrow">TACTICAL ROUTES · {analysis.sources?.join(', ') || '暂无结果'}</span><h2>本回合决策</h2></div><Badge tone={ready ? 'green' : 'gold'}><Activity size={12} /> {ready ? '同步中' : state.game_over ? '已结束' : '已暂停'}</Badge></section>
    <section className="routes">{ready && analysis.routes.map((route, index) => <RouteCard route={route} routeIndex={index} primary={index === 0} key={index} onToggle={toggleStep} />)}</section>
    <details className="arena"><summary>竞技场三选一 · 支持模糊名称</summary><div className="arena-form"><textarea value={arenaText} onChange={event => setArenaText(event.target.value)} placeholder="输入三张卡牌名称，以逗号或换行分隔" /><button onClick={() => void suggestArena()}>评分</button></div>{arenaPicks.map((pick, index) => <p key={index}>{index + 1}. {pick.name} · {Number(pick.score).toFixed(2)} <small>{pick.reasons?.join('、')}</small></p>)}</details></>}
    <footer>
      {ready && <div className="shortcut"><kbd>Alt</kbd>+<kbd>A</kbd> 分析</div>}
      <span className="bug-hint">{online && !switching && state.tracker_only
        ? '只读日志 · 模型与战术建议已关闭' : '只读日志与局部图片，不操作游戏'}</span>
    </footer>
  </main>
}

export function Dashboard() {
  const trackerMode = useTrackerMode(API)
  const [matches, setMatches] = useState<any[]>([]), [bugs, setBugs] = useState<any[]>([]), [note, setNote] = useState({ title: '', body: '' }), [weights, setWeights] = useState({ face_damage: 1, board: 1, resource: 1, safety: 1 }), [strategy, setStrategy] = useState('节奏'), [deck, setDeck] = useState<any>(null), [llama, setLlama] = useState<any>({ running: false }), [endpoints, setEndpoints] = useState<any[]>([]), [endpoint, setEndpoint] = useState<any>({ name: 'cloud-custom', base_url: 'https://api.example.com/v1', model: 'cloud-model', api_key: '', api_key_env: '', supports_thinking: false, location: 'cloud' }), [status, setStatus] = useState(''), [packTypes, setPackTypes] = useState<any[]>([]), [packType, setPackType] = useState('standard'), [pack, setPack] = useState<Pack | null>(null), [openings, setOpenings] = useState<any[]>([]), [calibration, setCalibration] = useState({ finish: 'normal', rarity: 'legendary', offset: 0 }), [newType, setNewType] = useState({ id: '', name: '' }), [pipelines, setPipelines] = useState<any[]>([])
  const { serviceId } = trackerMode
  const editingWeights = useRef(false)
  const { refresh: loadEndpoints, failed: endpointsFailed, ready: endpointsReady } = useDashboardRead(serviceId, useCallback(async () => {
    const data = await safeFetch('/api/llm/endpoints')
    return () => setEndpoints(data.endpoints || [])
  }, []))
  const { refresh: loadCatalog, failed: catalogFailed, ready: catalogReady } = useDashboardRead(serviceId, useCallback(async () => {
    const [typeData, pipelineData] = await Promise.all([safeFetch('/api/packs/types'), safeFetch('/api/vision/pipelines')])
    return () => {
      const types = typeData.types || []
      setPackTypes(types)
      setPackType(current => types.some((type: { id: string }) => type.id === current) ? current : 'standard')
      setPipelines(pipelineData.pipelines || [])
    }
  }, []))
  const { refresh: loadStats, failed: packsFailed, ready: statsReady } = useDashboardRead(catalogReady ? serviceId : undefined, useCallback(async () => {
    const statData = await safeFetch(`/api/packs/stats?pack_type_id=${encodeURIComponent(packType)}`)
    return () => {
      setPack(statData.packs?.[0] || null)
      setOpenings(statData.openings || [])
    }
  }, [packType]))
  const loadPacks = () => { loadCatalog(); loadStats() }
  const { refresh: load, failed: dataFailed, ready: dataReady } = useDashboardRead(serviceId, useCallback(async () => {
    const [history, bugData, llamaData, strategyData] = await Promise.all([
      safeFetch('/api/matches'), safeFetch('/api/knowledge/overrides'), safeFetch('/api/llm/llama/status'),
      safeFetch(`/api/strategy/weights?strategy=${encodeURIComponent(strategy)}`),
    ])
    return () => {
      setMatches(history.matches || [])
      setBugs(bugData.overrides || [])
      setLlama(llamaData)
      const w = strategyData?.weights
      if (w && !editingWeights.current) setWeights({
        face_damage: Number(w.face_damage ?? 1), board: Number(w.board ?? 1),
        resource: Number(w.resource ?? 1), safety: Number(w.safety ?? 1),
      })
    }
  }, [strategy]))
  const updateWeight = (key: keyof typeof weights, value: number) => {
    editingWeights.current = true
    setWeights(old => ({ ...old, [key]: value }))
  }
  const learn = async () => { try { await post(`/api/strategy/weights/${encodeURIComponent(strategy)}/tune`, { weights, source: 'dashboard_manual' }); const result = await post(`/api/strategy/weights/${encodeURIComponent(strategy)}/learn`, { base: weights }); setWeights(result.weights); setStatus(`策略已学习并保存（版本 ${result.version}）`) } catch { setStatus('策略学习需要本机策略 REST 端点') } }
  const buildDeck = async () => { try { const result = await post('/api/deck/build', { hero_id: 7, strategy, mode: 'standard', collection: [] }); setDeck(result); setStatus('卡组已由本机卡牌库构筑') } catch { setStatus('自动构筑需要已初始化的本地卡牌库') } }
  const startLlama = async () => { if (trackerMode.pure) return; try { const result = await post('/api/llm/llama/start', {}); setLlama(result); setStatus('本地 llama-server 已启动') } catch { setStatus('本地 llama-server 启动失败') } }
  const stopLlama = async () => { try { const result = await post('/api/llm/llama/stop', {}); setLlama(result); setStatus('本地 llama-server 已停止') } catch { setStatus('本地 llama-server 停止失败') } }
  const saveEndpoint = async () => { try { await post('/api/llm/endpoints', { ...endpoint, api_key: endpoint.api_key || undefined }); setStatus('LLM 端点配置已提交本机服务'); loadEndpoints() } catch { setStatus('端点配置仅保留在界面') } }
  const testEndpoint = async (name: string) => { if (trackerMode.pure) return; try { await post('/api/llm/endpoints/test', { name }); setStatus('连通测试成功') } catch { setStatus('端点连通测试失败') } }
  const bindCloud = async (name: string) => { try { await post('/api/llm/bindings', { cloud_endpoint: name }); setStatus(`已绑定云端主端点：${name}`) } catch { setStatus('绑定云端端点失败') } }
  const removeEndpoint = async (name: string) => { try { await safeFetch(`/api/llm/endpoints/${encodeURIComponent(name)}`, { method: 'DELETE' }); loadEndpoints() } catch { setStatus('删除端点失败') } }
  const addNote = async (event: React.FormEvent) => { event.preventDefault(); try { await post('/api/knowledge/overrides', { title: note.title, text: note.body, status: 'active' }); setNote({ title: '', body: '' }); void load() } catch { setStatus('速记仅在本机服务在线时保存') } }
  const addPackType = async () => { try { await post('/api/packs/types', newType); setNewType({ id: '', name: '' }); loadPacks() } catch { setStatus('卡包类型需要唯一 ID 和名称') } }
  const calibrate = async () => { try { await post('/api/packs/calibrate', { pack_type_id: packType, ...calibration, offset: Number(calibration.offset) }); loadPacks() } catch { setStatus('历史垫包校准失败') } }
  const reloadPipelines = async () => { try { await post('/api/vision/reload', {}); loadPacks(); setStatus('只读视觉 Pipeline 已热重载') } catch { setStatus('Pipeline 热重载失败') } }
  const probabilities = pack?.golden_pack_policy === 'all_golden' ? pack?.probabilities?.golden : pack?.probabilities?.normal
  return <main className="dashboard">
    <StartupDiagnostics api={API} controls={<>
    <label className="tracker-switch" title="切换仅对本次服务有效。使用 --tracker-only 启动可直接进入纯记牌模式">
      <input type="checkbox" checked={trackerMode.pure} disabled={!trackerMode.known || trackerMode.busy}
        onChange={e => void trackerMode.setEnabled(e.target.checked)} />
      纯记牌模式
      <small>{trackerMode.busy ? '切换中' : trackerMode.error ? '服务不可用，已暂停战术功能' :
        !trackerMode.known ? '正在确认服务状态' : trackerMode.pure ? '本次停用分析与复盘' : '开启后停用分析与复盘'}</small>
    </label>
    {typeof window !== 'undefined' && window.hsCopilot
      ? <button className="primary-btn" title="显示或隐藏悬浮窗" onClick={() => window.hsCopilot?.toggleOverlay()}>
          <PanelsTopLeft size={17} aria-hidden="true" /> 切换悬浮窗 <kbd>Alt+H</kbd>
        </button>
      : <a className="primary-btn" href="#/overlay"><PanelsTopLeft size={17} aria-hidden="true" /> 查看悬浮窗</a>}
    </>} />
    <div className="tracker-settings">
      <OverlaySettings />
      <DeckPreview api={API} />
      <TrackerDebugPanel api={API} />
    </div>
    {status && <div className="statusline">{status}</div>}
    <div className="dashboard-grid tracker-tools">
      <article>
        <h2><BookOpen aria-hidden="true" />查牌与速记</h2>
        <CardSearch api={API} serviceId={serviceId} />
        <details className="quick-notes">
          <summary>写一条速记</summary>
          <form className="note-form" onSubmit={addNote}>
            <input value={note.title} onChange={event => setNote({ ...note, title: event.target.value })}
              aria-label="速记标题" placeholder="速记标题" required />
            <textarea value={note.body} onChange={event => setNote({ ...note, body: event.target.value })}
              aria-label="速记内容" placeholder="机制或复盘结论" required />
            <button className="ghost-btn">保存速记</button>
          </form>
        </details>
      </article>
      <MatchHistory api={API} />
    </div>
    <details className="extra-tools">
      <summary>更多工具 · 构筑、复盘、开包与设置</summary>
      {(dataFailed || endpointsFailed || packsFailed || catalogFailed) && <div role="status" className="statusline">
        部分工具数据未更新
        <button type="button" className="ghost-btn" onClick={() => {
          if (dataFailed) load()
          if (endpointsFailed) loadEndpoints()
          if (catalogFailed) loadCatalog()
          if (packsFailed) loadStats()
        }}>重试读取</button>
      </div>}
      <div className="dashboard-grid">
        {!trackerMode.pure && <CoachPanel />}
        <article><div className="card-title"><Library /> 自动构筑</div><div className="form-row"><select value={strategy} onChange={event => { editingWeights.current = false; setStrategy(event.target.value) }}><option>快攻</option><option>节奏</option><option>控场</option><option>贪婪</option></select><button className="ghost-btn" onClick={() => void buildDeck()}>自动构筑</button></div>{deck && <button className="copy-btn" onClick={() => void navigator.clipboard.writeText(deck.deckstring)}><Copy size={14} />复制 Deckstring</button>}</article>
        {dataReady && <>
        <article><div className="card-title"><Activity /> 真实对局 <Badge tone="green">{matches.length} 场</Badge></div>{matches.slice(0, 4).map((match, index) => <div className="list-row" key={match.match_id || index}><strong>{match.opponent_class || '对手未知'}</strong><span>{match.result || '未记录'}</span><small>{trackerMode.pure ? null : match.notes || match.match_id}</small></div>)}</article>
        <article><div className="card-title"><AlertTriangle /> Bug 审核</div>{bugs.slice(0, 4).map((bug, index) => <div className="list-row" key={bug.id || index}><strong>{bug.title || bug.text}</strong><button onClick={() => void post(`/api/knowledge/overrides/${bug.id}/resolve`, {}).then(load)}>核销</button></div>)}</article>
        <article><div className="card-title"><Gauge /> 策略权重</div>{(['face_damage', 'board', 'resource', 'safety'] as const).map(key => <label className="weight-row" key={key}><span>{key}</span><input type="range" min="0" max="2" step="0.1" value={weights[key]} onChange={event => updateWeight(key, Number(event.target.value))} /><strong>{weights[key].toFixed(1)}</strong></label>)}<button className="ghost-btn" onClick={() => void learn()}>从对局学习</button><button className="ghost-btn" onClick={() => void post(`/api/strategy/weights/${encodeURIComponent(strategy)}/restore/${(weights as any).version || 1}`, {})}>恢复历史版本</button></article>
        </>}
        {endpointsReady && dataReady &&
        <article><div className="card-title"><BrainCircuit /> LLM 端点 <Badge tone={llama.running ? 'green' : 'gold'}>{llama.running ? '运行中' : '未启动'}</Badge><button className="ghost-btn" onClick={() => void startLlama()} disabled={trackerMode.pure || llama.running}>启动本地 llama</button><button className="ghost-btn" onClick={() => void stopLlama()} disabled={!llama.running}>停止</button></div><div className="segmented"><button className={endpoint.location === 'local' ? 'selected' : ''} onClick={() => setEndpoint({ ...endpoint, location: 'local' })}>本地</button><button className={endpoint.location === 'cloud' ? 'selected' : ''} onClick={() => setEndpoint({ ...endpoint, location: 'cloud' })}>云端</button></div><label className="check-row"><input type="checkbox" checked={endpoint.supports_thinking} onChange={event => setEndpoint({ ...endpoint, supports_thinking: event.target.checked })} />允许 thinking</label><input className="field" value={endpoint.name} onChange={event => setEndpoint({ ...endpoint, name: event.target.value })} placeholder="端点名称" /><input className="field" value={endpoint.model} onChange={event => setEndpoint({ ...endpoint, model: event.target.value })} placeholder="模型名称" /><input className="field" type="password" value={endpoint.api_key} onChange={event => setEndpoint({ ...endpoint, api_key: event.target.value })} placeholder="API Key（留空不覆盖）" /><input className="field" value={endpoint.api_key_env} onChange={event => setEndpoint({ ...endpoint, api_key_env: event.target.value })} placeholder="API Key 环境变量名（可选）" /><input className="field" value={endpoint.base_url} onChange={event => setEndpoint({ ...endpoint, base_url: event.target.value })} placeholder="OpenAI-Compatible Base URL" /><button className="ghost-btn" onClick={() => void saveEndpoint()}>保存端点</button>{endpoints.map(item => <div className="list-row" key={item.name}><strong>{item.name}</strong><small>{item.model} · API Key {item.has_api_key ? '已设置' : '未设置'}</small><button onClick={() => void bindCloud(item.name)}>设为云端主端点</button><button disabled={trackerMode.pure} onClick={() => void testEndpoint(item.name)}>测试连通</button><button onClick={() => void removeEndpoint(item.name)}><Trash2 size={12} /></button></div>)}</article>
        }
        {catalogReady && <>
        <article className="pack-dashboard"><div className="card-title"><PackageOpen /> 开包统计与保底</div><div className="form-row"><select value={packType} onChange={event => setPackType(event.target.value)}>{packTypes.map(type => <option value={type.id} key={type.id}>{type.name}</option>)}</select><button onClick={() => void loadPacks()}><RefreshCw size={13} /></button></div>
          {statsReady && <><PityLine title="史诗" value={probabilities?.epic} /><PityLine title="传说" value={probabilities?.legendary} /><p className="muted">实测粉尘：{pack?.observed?.dust ?? 0} · 传说欧非差：{pack?.luck?.legendary_delta ?? 0}</p><div className="form-row"><input value={newType.id} onChange={event => setNewType({ ...newType, id: event.target.value })} placeholder="新卡包 ID" /><input value={newType.name} onChange={event => setNewType({ ...newType, name: event.target.value })} placeholder="名称" /><button onClick={() => void addPackType()}><Plus size={13} /></button></div><div className="form-row"><select value={calibration.finish} onChange={event => setCalibration({ ...calibration, finish: event.target.value })}><option value="normal">普通</option><option value="golden">金色</option></select><select value={calibration.rarity} onChange={event => setCalibration({ ...calibration, rarity: event.target.value })}><option value="epic">史诗</option><option value="legendary">传说</option></select><input type="number" value={calibration.offset} onChange={event => setCalibration({ ...calibration, offset: Number(event.target.value) })} /><button onClick={() => void calibrate()}>校准</button></div>{openings.map(opening => <div className="list-row" key={opening.id}><small>{opening.opened_at}</small><span>{opening.pulls.map((pull: any) => pull.rarity).join(' / ')}</span><button onClick={() => void safeFetch(`/api/packs/open/${opening.id}`, { method: 'DELETE' }).then(() => void loadPacks())}><Trash2 size={12} /></button></div>)}</>}
        </article>
        <article><div className="card-title"><Radio /> 只读视觉 Pipeline</div><p className="muted">{pipelines.map(pipeline => pipeline.name).join('、') || '未加载'}</p><button className="ghost-btn" onClick={() => void reloadPipelines()}><RefreshCw size={13} />热重载资源</button><small className="muted">不含点击、按键或输入自动化。</small></article>
        </>}
      </div>
    </details>
    <footer className="dash-footer"><ShieldCheck size={15} aria-hidden="true" /> 记牌仅读取本机日志，战绩保存在本机。</footer></main>
}
function App() {
  const [route, setRoute] = useState(() => location.hash)
  useEffect(() => {
    const handleHashChange = () => setRoute(location.hash)
    window.addEventListener('hashchange', handleHashChange)
    return () => window.removeEventListener('hashchange', handleHashChange)
  }, [])
  return route.includes('dashboard') ? <Dashboard /> : <Overlay />
}
if (typeof document !== 'undefined') createRoot(document.getElementById('root')!).render(<App />)
