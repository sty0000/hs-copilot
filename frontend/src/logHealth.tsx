import React from 'react'

export const logLabels = {
  disconnected: '未连接', waiting: '等待对局', live: '同步中',
  stale: '已停滞', error: '读取异常',
}

export type LogStatus = {
  connected: boolean
  status: keyof typeof logLabels
  wait_reason?: 'perspective'
  ended?: boolean
  last_event_at: number | null
  stale_after_seconds: number
}

export const endedLabel = '本局已结束 · 等待下一局'

export function showGameEnd(status: LogStatus['status'], logs?: LogStatus, gameOver = logs?.ended) {
  return gameOver === true && logs?.connected === true && (logs.status === 'live' || logs.status === 'stale')
    && (status === 'live' || status === 'stale')
}

export function perspectiveWait(status: LogStatus['status'], logs?: LogStatus) {
  return status === 'waiting' && logs?.status === 'waiting' && logs.wait_reason === 'perspective'
    && !!logs.last_event_at
}

export function logState(logs?: LogStatus, now = Date.now()): keyof typeof logLabels {
  if (logs?.status === 'error') return 'error'
  if (!logs?.connected) return 'disconnected'
  if (logs.status !== 'live' && !perspectiveWait(logs.status, logs)) return logs.status
  if (!logs.last_event_at) return 'waiting'
  return now < (logs.last_event_at + logs.stale_after_seconds) * 1000 ? logs.status : 'stale'
}

export type LiveState = {
  log_status?: LogStatus
  game_over?: boolean
  tracker_only?: boolean
  state_revision?: number
  current_player?: 'me' | 'opponent' | 'unknown'
  hero_health?: number
  opponent_health?: number
}

export function turnPause(state: LiveState) {
  const { hero_health, opponent_health } = state
  if ((state.game_over ?? state.log_status?.ended) || (hero_health !== undefined && hero_health <= 0)
      || (opponent_health !== undefined && opponent_health <= 0)) return '对局已结束'
  if (state.current_player === 'opponent') return '对手回合，继续记牌'
  if (state.current_player !== 'me') return '等待日志确认行动方，继续记牌'
  if (!Number.isFinite(hero_health) || !Number.isFinite(opponent_health)
      || !Number.isSafeInteger(state.state_revision)) return '等待完整局面，继续记牌'
  return null
}

export function canAnalyze(state: LiveState) {
  return !state.tracker_only && logState(state.log_status) === 'live' && !turnPause(state)
}

export function LogHealth({ online, logs, pure, compact, now, gameOver }: {
  online: boolean; logs?: LogStatus; pure?: boolean; compact?: boolean; now?: number; gameOver?: boolean
}) {
  const status = online ? logState(logs, now) : 'disconnected'
  const time = logs?.last_event_at ? new Date(logs.last_event_at * 1000).toLocaleTimeString('zh-CN', {
    hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
  }) : '—'
  const lastEvent = '最近事件 ' + time
  if (showGameEnd(status, logs, gameOver)) {
    return <div className="notice" role="status" data-log="ended">
      <strong>{endedLabel}</strong>
      <div>服务已连接 · {lastEvent}</div>
    </div>
  }
  if (compact && pure && status === 'live') {
    const detail = '服务已连接 · 日志同步中 · ' + lastEvent
    return <div className="notice" role="status" data-log={status} title={detail} aria-label={detail}>
      {logLabels[status]} <time>{time}</time>
    </div>
  }
  return <div className="notice" role="status" data-log={status}>
    {perspectiveWait(status, logs) ? <>
      <strong>已读到对局 · 等待确认己方</strong>
      <div>服务已连接 · {lastEvent}</div>
    </> : <>
      服务{online ? '已连接' : '离线'} · 日志{logLabels[status]} ·{' '}
      {status === 'live' ? <time aria-label={lastEvent} title={lastEvent}>{time}</time> : lastEvent}
    </>}
    {!pure && status !== 'live' && <div>战术建议已暂停，等待有效对局日志</div>}
  </div>
}
