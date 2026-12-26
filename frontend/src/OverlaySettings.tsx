import React, { useEffect, useRef, useState } from 'react'
import './overlaySettings.css'

export type PreferenceState = {
  scale: number; opacity: number; font: number; locked: boolean; saved: boolean; revision: number
}
export type PreferenceChange = Partial<Pick<PreferenceState, 'scale' | 'opacity' | 'font' | 'locked'>> | 'reset'
type Bridge = {
  overlayPreferences: (change?: PreferenceChange) => Promise<PreferenceState>
  onOverlayPreferences: (callback: (v: PreferenceState) => void) => () => void
}
type View = { prefs?: PreferenceState; busy: boolean; failed: boolean }
const options = {
  scale: [80, 90, 100, 110, 125],
  font: [12, 13, 14],
  opacity: [60, 70, 80, 90, 100],
}

function desktop(): Bridge | undefined {
  const bridge = typeof window !== 'undefined' && window.hsCopilot
  if (!bridge || !bridge.overlayPreferences || !bridge.onOverlayPreferences) return
  return { overlayPreferences: bridge.overlayPreferences, onOverlayPreferences: bridge.onOverlayPreferences }
}

export function watchOverlayPreferences(bridge: Bridge, publish: (view: View) => void) {
  let prefs: PreferenceState | undefined
  let disposed = false
  let busy = false
  let failed = false
  function update() {
    if (!disposed) publish({ prefs, busy, failed })
  }
  function receive(value: PreferenceState) {
    if (disposed || (prefs && value?.revision < prefs.revision)) return
    failed = !Number.isSafeInteger(value?.revision) || value.revision < 0 ||
      typeof value.locked !== 'boolean' || typeof value.saved !== 'boolean' ||
      !options.scale.includes(value.scale) || !options.font.includes(value.font) || !options.opacity.includes(value.opacity)
    if (!failed) prefs = value
    update()
  }
  // A shortcut or a move can arrive while the initial IPC read is in flight.
  const unsubscribe = bridge.onOverlayPreferences(receive)
  async function request(change?: PreferenceChange) {
    if (disposed || busy) return
    busy = true
    update()
    const before = prefs
    try {
      receive(await bridge.overlayPreferences(change))
    } catch {
      if (change || before === prefs) failed = true
    } finally {
      busy = false
      update()
    }
  }
  void request()
  return { request, stop() { disposed = true; unsubscribe() } }
}

function useSettings() {
  const [view, setView] = useState<View>({ busy: false, failed: false })
  const watch = useRef<ReturnType<typeof watchOverlayPreferences> | null>(null)
  useEffect(() => {
    const bridge = desktop()
    if (!bridge) return
    const current = watch.current = watchOverlayPreferences(bridge, setView)
    return () => { current.stop(); watch.current = null }
  }, [])
  return { ...view, request: (change?: PreferenceChange) => void watch.current?.request(change) }
}

export function useOverlayPreferences(): PreferenceState | undefined {
  return useSettings().prefs
}

export function OverlaySettings() {
  const { prefs, busy, failed, request } = useSettings()
  if (!desktop()) return null
  function choice(key: keyof typeof options, label: string, unit: string) {
    return <label>{label}
      <select name={key} value={prefs?.[key]} disabled={busy}
        onChange={e => request({ [key]: Number(e.target.value) })}>
        {options[key].map(n => <option key={n} value={n}>{n}{unit}</option>)}
      </select>
    </label>
  }
  return <details className="overlay-settings">
    <summary>悬浮窗设置
      <span>{prefs ? prefs.locked ? '穿透已锁定' : '可交互' : failed ? '状态未知' : '读取中'} · Alt+L</span>
      {failed && <strong role="alert">设置同步失败，请重试</strong>}
      {prefs?.saved === false && <strong role="status">未保存，仅本次生效</strong>}
    </summary>
    <div className="overlay-options">
      {prefs && <>
        {choice('scale', '窗口缩放', '%')}
        {choice('font', '记牌字号', ' px')}
        {choice('opacity', '不透明度', '%')}
        <button className="overlay-lock" type="button" disabled={busy}
          onClick={() => request({ locked: !prefs.locked })}>{prefs.locked ? '解锁穿透' : '锁定穿透'}</button>
        <button className="overlay-reset" type="button" disabled={busy}
          onClick={() => request('reset')}>重置位置与外观</button>
      </>}
      {failed && <button type="button" disabled={busy} onClick={() => request()}>重新读取</button>}
    </div>
    <p>解锁后拖动悬浮窗标题栏调整位置。锁定后鼠标会穿过窗口。重置也会解除穿透锁。</p>
  </details>
}
