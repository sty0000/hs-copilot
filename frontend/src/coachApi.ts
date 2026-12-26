const localOrigins = new Set(['http://127.0.0.1:5173', 'http://localhost:5173'])
let nextId = 0

export async function requestCoach(file: File, game: number, serviceId: string, modeEpoch: number,
                                   signal: AbortSignal): Promise<unknown> {
  const bridge = window.hsCopilot
  if ((!bridge && !localOrigins.has(window.location.origin)) || signal.aborted ||
      !/\.log$/i.test(file.name) || !Number.isSafeInteger(file.size) || file.size <= 0 || file.size > 16 * 1024 * 1024 ||
      !Number.isSafeInteger(game) || game <= 0 || !Number.isSafeInteger(modeEpoch) || modeEpoch < 0 ||
      typeof serviceId !== 'string' || !/^[0-9a-f]{32}$/.test(serviceId)) throw new Error('无法使用该日志')
  try {
    const data = await file.arrayBuffer()
    if (signal.aborted || !(data instanceof ArrayBuffer) || data.byteLength !== file.size) throw new Error()
    if (bridge) {
      const id = ++nextId
      const cancel = () => bridge.cancelCoach(id)
      signal.addEventListener('abort', cancel, { once: true })
      try {
        const result = await bridge.coachLog(id, data, game, serviceId, modeEpoch)
        if (!result || signal.aborted) throw new Error()
        return result
      } finally {
        signal.removeEventListener('abort', cancel)
      }
    }
    const response = await fetch('http://127.0.0.1:8765/api/coach/log', {
      method: 'POST', body: data, redirect: 'error', credentials: 'omit', referrerPolicy: 'no-referrer',
      signal: AbortSignal.any([signal, AbortSignal.timeout(30000)]),
      headers: {
        'Content-Type': 'application/octet-stream', 'X-Local-Coach': serviceId,
        'X-Mode-Epoch': String(modeEpoch), 'X-Game-Number': String(game),
      },
    })
    if (!response.ok) throw new Error()
    const result = await response.json()
    if (signal.aborted) throw new Error()
    return result
  } catch {
    throw new Error('本机复盘未完成')
  }
}
