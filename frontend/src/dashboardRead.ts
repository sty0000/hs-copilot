import { useEffect, useMemo, useReducer, useState } from 'react'

// Each read returns a commit function. Old requests cannot write after a
// reconnect, option change or unmount. Never put user mutations in this path.
type Read = () => Promise<() => void>
type Request = { serviceId?: string; read: Read; attempt: number }
type Result = { request: Request; ok: boolean }

export function dashboardReadState(request: Request, result?: Result) {
  const current = result?.request === request ? result : undefined
  return { failed: current?.ok === false, ready: current?.ok === true }
}

export function startDashboardRead(serviceId: string | undefined, read: Read, fail: () => void) {
  if (!serviceId) return
  let current = true
  void read().then(commit => { if (current) commit() })
    .catch(() => { if (current) fail() })
  return () => { current = false }
}

export function useDashboardRead(serviceId: string | undefined, read: Read) {
  const [attempt, refresh] = useReducer((n: number) => n + 1, 0)
  // Bind the visible rows (including destructive controls) to the exact read
  // that produced them, even on the first render after a selection change.
  const request = useMemo(() => ({ serviceId, read, attempt }), [serviceId, read, attempt])
  const [result, setResult] = useState<Result>()
  useEffect(() => {
    return startDashboardRead(request.serviceId, async () => {
      const commit = await request.read()
      return () => {
        commit()
        setResult({ request, ok: true })
      }
    }, () => setResult({ request, ok: false }))
  }, [request])
  return { refresh, ...dashboardReadState(request, result) }
}
