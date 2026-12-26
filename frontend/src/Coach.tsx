import React, { useEffect, useRef, useState } from 'react'
import { requestCoach } from './coachApi'
import { trackerModeSnapshot } from './TrackerMode'

type Outcome = { target: number; damage: number; board_margin: number }
type Lesson = { game: number; turn: number; player: number; attacker: number; actual: Outcome; alternatives: Outcome[] }
type Report = { schema: 'attack-coach-v1'; completed_games: number; attacks: number; lessons: Lesson[] }
const reasons = {
  source: '攻击来源不在支持范围内', turn: '无法确认行动方或回合', board: '场面存在未支持的效果',
  hero: '英雄状态不完整', target: '无法核实原目标', deathrattle: '亡语结算不确定',
  lifesteal: '守方吸血结算不确定', no_alternative: '没有可复算的其他目标',
}
type Skip = { game: number; turn: number; player: number; reason: keyof typeof reasons }
type Detail = Omit<Report, 'schema'> & { schema: 'attack-coach-v2'; game: number; skipped: Skip[] }
type PairResult = { damage: number; board_margin: number; survivors: number }
type Sequence = {
  game: number; turn: number; player: number; attacker: number; target: number
  other_attacker: number; other_target: number; forward: PairResult; reverse: PairResult
}
type CombatReport = Omit<Detail, 'schema'> & { schema: 'attack-coach-v3'; sequences: Sequence[] }
type Session = { serviceId: string; modeEpoch: number }

function fields(value: unknown, keys: string): value is Record<string, unknown> {
  return !!value && typeof value === 'object' && !Array.isArray(value)
    && Object.keys(value).length === keys.split(' ').length
    && keys.split(' ').every(key => Object.prototype.hasOwnProperty.call(value, key))
}

function integer(value: unknown, min = 0, max = Number.MAX_SAFE_INTEGER): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= min && value <= max
}

function outcome(value: unknown, allowHealing: boolean): value is Outcome {
  return fields(value, 'board_margin damage target') && integer(value.target, 0, 7)
    && integer(value.damage, allowHealing ? Number.MIN_SAFE_INTEGER : 0) && integer(value.board_margin, Number.MIN_SAFE_INTEGER)
}

function validLesson(value: unknown, allowHealing = false): value is Lesson {
  if (!fields(value, 'actual alternatives attacker game player turn') || !integer(value.game, 1)
      || !integer(value.turn, 1) || !integer(value.player, 1, 2) || !integer(value.attacker, 1, 7)
      || !outcome(value.actual, allowHealing) || !Array.isArray(value.alternatives)
      || !value.alternatives.length || value.alternatives.length > 7
      || !value.alternatives.every(item => outcome(item, allowHealing))) return false
  const targets = [value.actual, ...value.alternatives].map(item => item.target)
  return new Set(targets).size === targets.length
}

export async function readCoachReport(file: File): Promise<Report> {
  if (!/\.json$/i.test(file.name) || file.size > 2_000_000) throw new Error()
  const data: unknown = JSON.parse(await file.text())
  if (!fields(data, 'attacks completed_games lessons schema') || data.schema !== 'attack-coach-v1'
      || !integer(data.completed_games) || !integer(data.attacks) || !Array.isArray(data.lessons)
      || data.lessons.length > data.attacks || (data.lessons.length && !data.completed_games)
      || !data.lessons.every(item => validLesson(item))) throw new Error()
  return data as Report
}

function pairResult(value: unknown): value is PairResult {
  return fields(value, 'damage board_margin survivors') && integer(value.survivors, 0, 7)
    && integer(value.damage, Number.MIN_SAFE_INTEGER) && integer(value.board_margin, Number.MIN_SAFE_INTEGER)
}

function validSequence(value: unknown, game: number): value is Sequence {
  if (!fields(value, 'game turn player attacker target other_attacker other_target forward reverse')
      || value.game !== game || !integer(value.turn, 1) || !integer(value.player, 1, 2)
      || !integer(value.attacker, 1, 7) || !integer(value.other_attacker, 1, 7) || value.attacker === value.other_attacker
      || !integer(value.target, 0, 7) || !integer(value.other_target, 0, 7)
      || !pairResult(value.forward) || !pairResult(value.reverse)) return false
  const { forward, reverse } = value
  return forward.damage !== reverse.damage || forward.board_margin !== reverse.board_margin
    || forward.survivors !== reverse.survivors
}

export function detailedReport(data: unknown, game: number): Detail | CombatReport {
  const combat = !!data && typeof data === 'object' && 'schema' in data && data.schema === 'attack-coach-v3'
  const keys = 'schema game completed_games attacks lessons skipped'
  if (!integer(game, 1) || !fields(data, combat ? keys + ' sequences' : keys)
      || (!combat && data.schema !== 'attack-coach-v2') || data.game !== game || data.completed_games !== 1
      || !integer(data.attacks) || !Array.isArray(data.lessons) || !Array.isArray(data.skipped)
      || data.lessons.length + data.skipped.length !== data.attacks
      || !data.lessons.every(item => validLesson(item, combat) && item.game === game)
      || (combat && (!Array.isArray(data.sequences) || data.sequences.length > data.attacks
        || !data.sequences.every(item => validSequence(item, game))))
      || !data.skipped.every(item => fields(item, 'game turn player reason') && item.game === game
        && integer(item.turn) && integer(item.player, 0, 2) && typeof item.reason === 'string'
        && Object.prototype.hasOwnProperty.call(reasons, item.reason))) throw new Error()
  return data as Detail | CombatReport
}

function validLog(file: File) {
  return /\.log$/i.test(file.name) && integer(file.size, 1, 16 * 1024 * 1024)
}

export function selectedGame(file: File | undefined, number: string) {
  const game = Number(number)
  if (file && validLog(file) && /^[1-9]\d*$/.test(number) && integer(game, 1, 128)) return game
}

const target = (position: number) => position ? `对方随从 #${position}` : '对方英雄'
const signed = (value: number) => value > 0 ? `+${value}` : String(value)

const netDamage = (damage: number) => damage < 0 ? `守方吸血回复 ${-damage} 点` : `敌方血甲净减 ${damage} 点`

export function LessonView({ lesson, combat = false }: { lesson: Lesson; combat?: boolean }) {
  const { game, turn, player, attacker, actual, alternatives } = lesson
  return <section aria-label="攻击目标对照">
    <p>第 {game} 局 · 回合 {turn} · 玩家 {player} 的随从 #{attacker}</p>
    <p>实战攻击{target(actual.target)}，{combat ? netDamage(actual.damage) : `对英雄造成 ${actual.damage} 点有效伤害`}，场攻差 {signed(actual.board_margin)}。</p>
    {alternatives.map(other => {
      const damage = other.damage - actual.damage
      const margin = other.board_margin - actual.board_margin
      return <p key={other.target}>改打{target(other.target)} · {combat ? `${netDamage(other.damage)}（相差 ${signed(damage)}）` : `有效伤害 ${signed(damage)}`} · 场攻差 {signed(margin)}
        {damage * margin < 0 && <strong>{damage > 0 ? '，增加抢血但损失场攻' : '，放弃部分伤害换取场攻'}</strong>}
      </p>
    })}
    <small className="muted">{combat ? '血甲净减计入守方吸血。括号和场攻差表示相对实战的变化。' : '改打数值为相对实战的变化。有效伤害含护甲，场攻差为行动方减对方。'}只比较这次攻击，不预测胜负。</small>
  </section>
}

function pairSummary(result: PairResult) {
  const net = result.damage < 0 ? `守方吸血后血甲净增 ${-result.damage} 点` : netDamage(result.damage)
  return `${net} · 场攻差 ${signed(result.board_margin)} · 行动方存活 ${result.survivors} 个随从`
}

export function SequenceView({ sequences }: { sequences: Sequence[] }) {
  if (!sequences.length) return null
  return <details>
    <summary>模拟两步攻击顺序 · {sequences.length} 组</summary>
    <small className="muted">位置按第一步前的场面编号。两种顺序均从当时的公开场面模拟，不读取实战第二步。</small>
    {sequences.map((s, i) => <section key={i}>
      <p>第 {s.game} 局 · 回合 {s.turn} · 玩家 {s.player}</p>
      <p>A 随从 #{s.attacker} 攻击{target(s.target)} · B 随从 #{s.other_attacker} 攻击{target(s.other_target)}</p>
      <p>A → B · {pairSummary(s.forward)}</p>
      <p>B → A · {pairSummary(s.reverse)}</p>
    </section>)}
  </details>
}

export function SkippedView({ skipped }: { skipped: Skip[] }) {
  if (!skipped.length) return null
  return <details>
    <summary>跳过 {skipped.length} 次攻击</summary>
    {skipped.map(({ game, player, turn, reason }, i) => <p key={i}>
      第 {game} 局 · 回合 {turn || '未知'} · 玩家 {player || '未知'} · {reasons[reason]}
    </p>)}
  </details>
}

function LocalReport({ serviceId, modeEpoch }: Session) {
  const [report, setReport] = useState<Report | Detail | CombatReport>()
  const [log, setLog] = useState<File>()
  const [number, setNumber] = useState('')
  const game = selectedGame(log, number)
  const pending = useRef<AbortController | null>(null)
  useEffect(() => () => pending.current?.abort(), [])
  const [index, setIndex] = useState(0)
  const [status, setStatus] = useState('')
  const [loading, setLoading] = useState(false)
  const load = async (file: File, selected?: number) => {
    if (pending.current) return
    const controller = pending.current = new AbortController()
    setReport(undefined)
    setLoading(true)
    setStatus(selected ? '正在本机复盘…' : '正在检查报告…')
    try {
      const next = selected
        ? detailedReport(await requestCoach(file, selected, serviceId, modeEpoch, controller.signal), selected)
        : await readCoachReport(file)
      if (controller.signal.aborted) return
      setIndex(0)
      setReport(next)
      const summary = next.schema === 'attack-coach-v1' ? `完赛 ${next.completed_games} 局` : `第 ${next.game} 局`
      setStatus(`${summary} · 可对照 ${next.lessons.length} / ${next.attacks} 次攻击`)
    } catch {
      if (!controller.signal.aborted) setStatus(selected
        ? '无法复盘，请确认日志完整、局次正确且对局已结束。'
        : '无法读取，请选择 replay_coach.py 生成的 JSON 报告（不超过 2 MB）。')
    } finally {
      pending.current = null
      if (!controller.signal.aborted) setLoading(false)
    }
  }
  return <>
    <p className="muted">选择 Power.log（最多 16 MiB），只通过本机回环处理，不保存日志或报告。按有开局记录的非观战对局从 1 开始计数。</p>
    <input type="file" aria-label="选择对局日志" accept=".log" disabled={loading} onChange={event => {
      const file = event.currentTarget.files?.[0]
      setLog(file)
      setNumber('')
      setReport(undefined)
      setStatus(file && !validLog(file) ? '请选择不超过 16 MiB 的非空 .log 文件。' : '')
    }} />
    <div className="form-row">
      <label>局次 <input inputMode="numeric" value={number} disabled={loading} onChange={event => {
        setNumber(event.currentTarget.value)
        setReport(undefined)
        setStatus('')
      }} /></label>
      <button disabled={loading || !game} onClick={() => { if (log && game) void load(log, game) }}>生成复盘</button>
    </div>
    <p className="muted">也可读取已有 JSON 报告（最多 2 MB）。</p>
    <input type="file" aria-label="选择赛后报告" accept=".json" disabled={loading} onChange={event => {
      const file = event.currentTarget.files?.[0]
      event.currentTarget.value = ''
      if (file) void load(file)
    }} />
    <p role="status">{status}</p>
    {report && 'skipped' in report && <SkippedView skipped={report.skipped} />}
    {report?.schema === 'attack-coach-v3' && <SequenceView sequences={report.sequences} />}
    {report?.lessons[index] && <>
      <LessonView lesson={report.lessons[index]} combat={report.schema === 'attack-coach-v3'} />
      <div className="form-row">
        <button disabled={index === 0} onClick={() => setIndex(index - 1)}>上一条</button>
        <span>{index + 1} / {report.lessons.length}</span>
        <button disabled={index + 1 === report.lessons.length} onClick={() => setIndex(index + 1)}>下一条</button>
      </div>
    </>}
  </>
}

function ActiveCoach() {
  const [session, setSession] = useState<Session>()
  useEffect(() => {
    let disposed = false
    let timer: number
    let socket: WebSocket | undefined
    let previous: ReturnType<typeof trackerModeSnapshot> | undefined
    const connect = () => {
      const disconnect = () => {
        if (disposed) return
        setSession(undefined)
        window.clearTimeout(timer)
        const old = socket
        socket = undefined
        old?.close()
        timer = window.setTimeout(connect, 3000)
      }
      const heartbeat = () => {
        window.clearTimeout(timer)
        timer = window.setTimeout(disconnect, 3000)
      }
      try {
        const ws = socket = new WebSocket('ws://127.0.0.1:8765/ws/events')
        heartbeat()
        ws.onmessage = event => {
          if (disposed || ws !== socket) return
          try {
            const { tracker_only, state_revision, mode_epoch, service_id } = JSON.parse(event.data)
            previous = trackerModeSnapshot({ tracker_only, state_revision, mode_epoch, service_id }, previous)
            setSession(tracker_only ? undefined : { serviceId: service_id, modeEpoch: mode_epoch })
            heartbeat()
          } catch { disconnect() }
        }
        ws.onclose = ws.onerror = () => { if (socket === ws) disconnect() }
      } catch { disconnect() }
    }
    connect()
    return () => {
      disposed = true
      window.clearTimeout(timer)
      socket?.close()
    }
  }, [])
  return session ? <LocalReport key={`${session.serviceId}:${session.modeEpoch}`} {...session} />
    : <p className="muted">请连接本机服务并关闭纯记牌模式后查看复盘。</p>
}

export function CoachPanel() {
  const [open, setOpen] = useState(false)
  return <article>
    <div className="card-title">赛后复盘 · 换个目标</div>
    <button className="ghost-btn" aria-expanded={open} onClick={() => setOpen(!open)}>
      {open ? '关闭并清空' : '查看攻击对照'}
    </button>
    {open && <ActiveCoach />}
  </article>
}
