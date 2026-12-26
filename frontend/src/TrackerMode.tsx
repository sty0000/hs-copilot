import { useCallback, useEffect, useRef, useState } from 'react'

type Mode = { known: boolean; pure: boolean; busy: boolean; error: boolean; serviceId?: string }
type Snapshot = { tracker_only: boolean; state_revision: number; mode_epoch: number; service_id: string }
const unavailable: Mode = { known: false, pure: true, busy: false, error: false }
const channelName = 'hs-copilot-tracker-mode'
let channel: BroadcastChannel | undefined
const listeners = new Set<() => void>()

function openChannel() {
  try { return new BroadcastChannel(channelName) }
  catch { return undefined } // Polling and the overlay WebSocket remain authoritative.
}

export function notifyTrackerMode() {
  const sender = channel ?? openChannel()
  try { sender?.postMessage('invalidate') }
  finally { if (sender !== channel) sender?.close() }
}

export function subscribeTrackerMode(listener: () => void) {
  listeners.add(listener)
  channel ??= openChannel()
  if (channel) channel.onmessage = event => {
    if (event.data === 'invalidate') listeners.forEach(refresh => refresh())
  }
  return () => {
    listeners.delete(listener)
    if (!listeners.size) {
      channel?.close()
      channel = undefined
    }
  }
}

export function trackerModeSnapshot(value: Snapshot, previous?: Snapshot): Snapshot {
  if (typeof value?.tracker_only !== 'boolean' || typeof value.service_id !== 'string' ||
      !value.service_id.trim() || !Number.isSafeInteger(value.state_revision) || value.state_revision < 0 ||
      !Number.isSafeInteger(value.mode_epoch) || value.mode_epoch < 0) throw new Error('Invalid mode')
  if (previous?.service_id === value.service_id &&
      (value.mode_epoch < previous.mode_epoch || value.state_revision < previous.state_revision ||
       (value.mode_epoch === previous.mode_epoch && value.tracker_only !== previous.tracker_only))) {
    throw new Error('Stale mode')
  }
  return value
}

// Keep one request per window. Invalidation cancels an old read, never a
// pending write. A POST acknowledgement cannot re-enable coaching by itself.
export function watchTrackerMode(api: string, update: (mode: Mode) => void) {
  let current: AbortController | undefined
  let previous: Snapshot | undefined
  let mode = unavailable
  let disposed = false
  const publish = (next: Mode) => {
    mode = next
    update(mode)
  }
  const request = async (enabled?: boolean): Promise<void> => {
    if (disposed || current) return
    const writing = enabled !== undefined
    if (writing && !mode.known) return
    const controller = current = new AbortController()
    if (writing) publish({ ...unavailable, busy: true })
    const timeout = setTimeout(() => controller.abort(), 3000)
    let success = false
    try {
      const response = await fetch(api + '/api/tracker/mode', {
        signal: controller.signal, cache: 'no-store', redirect: 'error',
        ...(writing ? {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ enabled }),
        } : {}),
      })
      if (!response.ok) throw new Error('Unavailable')
      const result = trackerModeSnapshot(await response.json(), previous)
      if (controller.signal.aborted || current !== controller || disposed) return
      if (writing && result.tracker_only !== enabled) throw new Error('Mode mismatch')
      previous = result
      success = true
      if (!writing) publish({
        known: true, pure: result.tracker_only, busy: false, error: false, serviceId: result.service_id,
      })
    } catch {
      // Failure is published only if this is still the latest request.
    } finally {
      clearTimeout(timeout)
      if (!disposed && current === controller) {
        current = undefined
        if (!success) publish({ ...unavailable, error: true })
        if (writing) {
          notifyTrackerMode()
          if (success) {
            publish(unavailable)
            await request()
          }
        }
      }
    }
  }
  function cancelRead() {
    current?.abort()
    current = undefined
  }
  const unsubscribe = subscribeTrackerMode(() => {
    if (mode.busy) return
    cancelRead()
    publish(unavailable)
    void request()
  })
  void request()
  const timer = setInterval(() => { void request() }, 1000)
  return {
    setEnabled(enabled: boolean) {
      if (!disposed && mode.known && !mode.busy) {
        cancelRead()
        return request(enabled)
      }
      return Promise.resolve()
    },
    stop() {
      disposed = true
      clearInterval(timer)
      unsubscribe()
      cancelRead()
    },
  }
}

export function useTrackerMode(api: string) {
  const [mode, setMode] = useState(unavailable)
  const watch = useRef<ReturnType<typeof watchTrackerMode> | null>(null)
  useEffect(() => {
    setMode(unavailable)
    watch.current = watchTrackerMode(api, setMode)
    return () => { watch.current?.stop(); watch.current = null }
  }, [api])
  const setEnabled = useCallback((enabled: boolean) => watch.current?.setEnabled(enabled) ?? Promise.resolve(), [])
  return { ...mode, setEnabled }
}
