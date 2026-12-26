import { useEffect, useState } from 'react'
import { deckReference, type ReferenceChange, type ReferenceState, type ReferenceStamp } from './deckReference'

export function ReferencePicker({ code }: { code?: string }) {
  const [pending, setPending] = useState<ReferenceChange>()
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')

  async function prepare(deckstring: string | null) {
    setBusy(true)
    setMessage('')
    try {
      const state = await deckReference()
      if (deckstring && !state.eligible && !state.active) setMessage(state.reason!)
      else if (!deckstring && !state.active) setMessage('当前已是自动识别。')
      else {
        setPending({ service_id: state.service_id, state_revision: state.state_revision, deckstring })
        setMessage(`第 ${state.turn} 回合 · ` + (deckstring
          ? '仅本局用这套主牌估算余牌，暂停精确概率。'
          : '撤销手选，恢复日志识别的牌表。'))
      }
    } catch {
      setMessage('暂时无法确认对局，请检查本机服务连接。')
    } finally {
      setBusy(false)
    }
  }

  async function confirm(change: ReferenceChange) {
    setBusy(true)
    try {
      const result = await deckReference(change)
      setMessage(result.active ? '本次已切换为手选估算，请在悬浮窗核对。' : '已恢复自动识别。')
    } catch (error) {
      setMessage(error instanceof Error && error.name === 'Error' ? error.message : '请检查本机服务连接。')
    } finally {
      setPending(undefined)
      setBusy(false)
    }
  }

  return <div className="save-version">
    <div className="button-row">
      {pending ? <>
        <button className="primary-btn" disabled={busy} onClick={() => void confirm(pending)}>
          {pending.deckstring ? '确认手选' : '确认恢复'}
        </button>
        <button className="ghost-btn" disabled={busy} onClick={() => { setPending(undefined); setMessage('') }}>取消</button>
      </> : <>
        {code && <button className="ghost-btn" disabled={busy} onClick={() => void prepare(code)}>本局手选</button>}
        <button className="ghost-btn" disabled={busy} onClick={() => void prepare(null)}>恢复自动识别</button>
      </>}
    </div>
    <p role="status">{busy ? '正在核对本局…' : message || '仅纯记牌模式支持手选。结束、换局或退出该模式时自动清除。'}</p>
  </div>
}

export function currentReference(stamp: ReferenceStamp, result?: ReferenceState) {
  return result?.active && stamp.service_id === result.service_id &&
    stamp.state_revision === result.state_revision ? result : undefined
}

export function useReference(active: boolean, stamp: ReferenceStamp) {
  const [result, setResult] = useState<ReferenceState>()
  const [failed, setFailed] = useState(false)
  const { service_id, state_revision } = stamp
  useEffect(() => {
    let stopped = false
    let timer: number | undefined
    setResult(undefined)
    setFailed(false)
    if (!active) return
    async function load() {
      try {
        const next = await deckReference()
        if (stopped) return
        if (!currentReference({ service_id, state_revision }, next)) throw new Error()
        setResult(next)
        setFailed(false)
      } catch {
        if (stopped) return
        setFailed(true)
        timer = window.setTimeout(load, 2000)
      }
    }
    void load()
    return () => { stopped = true; window.clearTimeout(timer) }
  }, [active, service_id, state_revision])
  return { reference: active ? currentReference(stamp, result) : undefined, failed }
}
