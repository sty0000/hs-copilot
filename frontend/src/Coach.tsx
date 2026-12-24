import React, { useEffect, useState } from 'react'

type Outcome = { target: number; damage: number; board_margin: number }
type Lesson = { game: number; turn: number; player: number; attacker: number; actual: Outcome; alternatives: Outcome[] }
type Report = { schema: 'attack-coach-v1'; completed_games: number; attacks: number; lessons: Lesson[] }

function fields(value: unknown, keys: string): value is Record<string, unknown> {
  return !!value && typeof value === 'object' && !Array.isArray(value)
    && Object.keys(value).length === keys.split(' ').length
    && keys.split(' ').every(key => Object.prototype.hasOwnProperty.call(value, key))
}

function integer(value: unknown, min = 0, max = Number.MAX_SAFE_INTEGER): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= min && value <= max
}

function outcome(value: unknown): value is Outcome {
  return fields(value, 'board_margin damage target') && integer(value.target, 0, 7)
    && integer(value.damage) && integer(value.board_margin, Number.MIN_SAFE_INTEGER)
}

function validLesson(value: unknown): value is Lesson {
  if (!fields(value, 'actual alternatives attacker game player turn') || !integer(value.game, 1)
      || !integer(value.turn, 1) || !integer(value.player, 1, 2) || !integer(value.attacker, 1, 7)
      || !outcome(value.actual) || !Array.isArray(value.alternatives)
      || !value.alternatives.length || value.alternatives.length > 7 || !value.alternatives.every(outcome)) return false
  const targets = [value.actual, ...value.alternatives].map(item => item.target)
  return new Set(targets).size === targets.length
}

export async function readCoachReport(file: File): Promise<Report> {
  if (!/\.json$/i.test(file.name) || file.size > 2_000_000) throw new Error()
  const data: unknown = JSON.parse(await file.text())
  if (!fields(data, 'attacks completed_games lessons schema') || data.schema !== 'attack-coach-v1'
      || !integer(data.completed_games) || !integer(data.attacks) || !Array.isArray(data.lessons)
      || data.lessons.length > data.attacks || (data.lessons.length && !data.completed_games)
      || !data.lessons.every(validLesson)) throw new Error()
  return data as Report
}

const target = (position: number) => position ? `对方随从 #${position}` : '对方英雄'
const signed = (value: number) => value > 0 ? `+${value}` : String(value)

export function LessonView({ lesson }: { lesson: Lesson }) {
  const { game, turn, player, attacker, actual, alternatives } = lesson
  return <section aria-label="攻击目标对照">
    <p>第 {game} 局 · 回合 {turn} · 玩家 {player} 的随从 #{attacker}</p>
    <p>实战攻击{target(actual.target)}，对英雄造成 {actual.damage} 点有效伤害，场攻差 {signed(actual.board_margin)}。</p>
    {alternatives.map(other => {
      const damage = other.damage - actual.damage
      const margin = other.board_margin - actual.board_margin
      return <p key={other.target}>改打{target(other.target)} · 有效伤害 {signed(damage)} · 场攻差 {signed(margin)}
        {damage * margin < 0 && <strong>{damage > 0 ? '，增加抢血但损失场攻' : '，放弃部分伤害换取场攻'}</strong>}
      </p>
    })}
    <small className="muted">改打数值为相对实战的变化。有效伤害含护甲，场攻差为行动方减对方。只比较这次攻击，不预测胜负。</small>
  </section>
}

function LocalReport() {
  const [report, setReport] = useState<Report>()
  const [index, setIndex] = useState(0)
  const [status, setStatus] = useState('')
  const [loading, setLoading] = useState(false)
  const select = async (file: File) => {
    setReport(undefined)
    setLoading(true)
    setStatus('正在检查报告…')
    try {
      const next = await readCoachReport(file)
      setIndex(0)
      setReport(next)
      setStatus(`完赛 ${next.completed_games} 局 · 可对照 ${next.lessons.length} / ${next.attacks} 次攻击`)
    } catch {
      setStatus('无法读取，请选择 replay_coach.py 生成的 JSON 报告（不超过 2 MB）。')
    } finally {
      setLoading(false)
    }
  }
  return <>
    <p className="muted">选择 replay_coach.py 生成的 JSON 报告。只在本机读取，无需上传游戏日志。</p>
    <input type="file" aria-label="选择赛后报告" accept=".json" disabled={loading} onChange={event => {
      const file = event.currentTarget.files?.[0]
      event.currentTarget.value = ''
      if (file) void select(file)
    }} />
    <p role="status">{status}</p>
    {report?.lessons[index] && <>
      <LessonView lesson={report.lessons[index]} />
      <div className="form-row">
        <button disabled={index === 0} onClick={() => setIndex(index - 1)}>上一条</button>
        <span>{index + 1} / {report.lessons.length}</span>
        <button disabled={index + 1 === report.lessons.length} onClick={() => setIndex(index + 1)}>下一条</button>
      </div>
    </>}
  </>
}

function ActiveCoach() {
  const [enabled, setEnabled] = useState(false)
  useEffect(() => {
    let disposed = false
    let timer: number
    let socket: WebSocket | undefined
    const connect = () => {
      const disconnect = () => {
        if (disposed) return
        setEnabled(false)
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
            setEnabled(JSON.parse(event.data)?.tracker_only === false)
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
  return enabled ? <LocalReport /> : <p className="muted">请连接本机服务并关闭纯记牌模式后查看复盘。</p>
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
