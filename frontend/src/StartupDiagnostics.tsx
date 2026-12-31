import React, { useEffect, useState } from 'react'
import { RefreshCw } from 'lucide-react'
import { CardImport } from './CardImport'
import { endedLabel, logLabels, logState, perspectiveWait, showGameEnd, type LogStatus } from './logHealth'
import './startup.css'

type Diagnostics = {
  version: string
  logs: LogStatus
  log_discovery?: {
    source: 'auto' | 'override'; root_count: number | null; session_found: boolean; power_found: boolean
  }
  log_config?: { status: 'ok' | 'missing' | 'incomplete' | 'unreadable' | 'override' | 'unknown'; missing?: string[] }
  catalog: { total: number; patch: string | null; mixed: boolean }
  deck: {
    received: number; expected: number | null; mapped: number; missing: number
    ambiguous: number; complete: boolean; exact: boolean; manual_reference?: boolean; unknown_transfer?: boolean
  }
}

export const LOG_CONFIG_SNIPPET = `[Power]
LogLevel=1
FilePrinting=True
ConsolePrinting=False
ScreenPrinting=False
Verbose=True

[Decks]
LogLevel=1
FilePrinting=True
ConsolePrinting=False
ScreenPrinting=False`

const logHints = {
  disconnected: '请检查日志目录和读取权限。',
  waiting: '等待对局开始或确认行动方',
  stale: '请检查日志是否仍在写入。',
  error: '请检查日志格式和权限后重新开局。',
  live: '',
}

export function watchDiagnostics(api: string, update: (value: Diagnostics | null) => void) {
  let active = true
  let controller: AbortController | undefined
  async function poll() {
    controller?.abort()
    const request = controller = new AbortController()
    const timeout = setTimeout(() => request.abort(), 3500)
    try {
      const response = await fetch(api + '/api/diagnostics', { signal: request.signal, cache: 'no-store' })
      if (!response.ok) throw new Error()
      const data = await response.json()
      if (!data?.logs || !data.catalog || !data.deck || typeof data.version !== 'string') throw new Error()
      if (active && controller === request) update(request.signal.aborted ? null : data)
    } catch {
      if (active && controller === request) update(null)
    } finally {
      clearTimeout(timeout)
    }
  }
  void poll()
  const interval = setInterval(poll, 5000)
  return () => {
    active = false
    clearInterval(interval)
    controller?.abort()
  }
}

function logGuide(discovery: Diagnostics['log_discovery'], phase: keyof typeof logHints) {
  if (!discovery || phase !== 'disconnected') return logHints[phase]
  if (discovery.root_count == null) return '正在检查日志目录'
  if (!discovery.root_count) return discovery.source === 'override'
    ? '指定的日志目录不可用，请检查 HS_LOGS_DIR。' : '未找到日志目录，请检查游戏安装位置。'
  if (!discovery.session_found) return '已找到日志目录，等待新的对局会话。'
  if (!discovery.power_found) return '已找到会话，尚未读到 Power.log。请检查日志设置和读取权限。'
  return logHints[phase]
}

type SetupProps = { data: Diagnostics | null | undefined; refresh?: () => void }

function LogSetup({ data, refresh }: SetupProps) {
  const [copied, setCopied] = useState(false)
  if (!data) return <>
    <h2>游戏日志</h2>
    {data === undefined ? <p>正在连接本机服务…</p> : <>
      <p>请检查本机后端是否启动及 8765 端口是否被占用。每 5 秒自动重试。</p>
      <div className="setup-tools"><button onClick={refresh}>重新连接</button></div>
    </>}
  </>
  const { logs, log_discovery: discovery, log_config: logConfig } = data
  const phase = logState(logs)
  const opening = perspectiveWait(phase, logs)
  const ended = showGameEnd(phase, logs)
  const time = logs.last_event_at ? new Date(logs.last_event_at * 1000).toLocaleTimeString('zh-CN', { hour12: false }) : '—'
  const source = discovery?.source === 'override' ? '指定目录' : '自动发现'
  const needsConfig = logConfig?.status === 'missing' || logConfig?.status === 'incomplete' || logConfig?.status === 'unreadable'
  function copySnippet() {
    navigator.clipboard?.writeText(LOG_CONFIG_SNIPPET).then(() => {
      setCopied(true)
      setTimeout(() => setCopied(false), 2000)
    }).catch(() => {})
  }
  return <>
    <h2>游戏日志 <span data-warning={!ended && phase !== 'live' && phase !== 'waiting'}>
      {ended ? endedLabel : opening ? '等待确认己方' : logLabels[phase]}
    </span></h2>
    {!!logs.last_event_at && <b>最近事件 {time}</b>}
    {!ended && phase !== 'live' && <p>{opening
      ? '已收到对局日志。提交换牌或出现可用操作后，记牌器会自动核对己方。'
      : logGuide(discovery, phase)}</p>}
    {needsConfig && <div className="log-config-guide" role="status">
      <strong>{logConfig.status === 'missing' ? '未检测到炉石 log.config'
        : logConfig.status === 'unreadable' ? '无法读取炉石 log.config'
        : 'log.config 缺少必要日志项'}</strong>
      <p>记牌器只读本地日志，不会修改游戏文件。请创建或补全 <code>%LOCALAPPDATA%\Blizzard\Hearthstone\log.config</code> 后重启炉石传说。</p>
      {!!logConfig.missing?.length && <p>缺少：{logConfig.missing.join('、')}</p>}
      <pre>{LOG_CONFIG_SNIPPET}</pre>
      <button type="button" onClick={copySnippet}>{copied ? '已复制配置' : '复制 log.config 配置'}</button>
    </div>}
    <div className="setup-tools">
      <details>
        <summary>日志目录设置</summary>
        <p>本机服务版本 · v{data.version}</p>
        {discovery && <p>当前来源 · {source}</p>}
        {logConfig && <p>log.config · {logConfig.status === 'ok' ? '已启用 Power 与 Decks' : logConfig.status === 'override' ? '使用自定义日志目录' : logConfig.status}</p>}
        <p>使用游戏安装目录下的 <code>Logs</code>，里面应有以 <code>Hearthstone_</code> 开头的会话目录。不要选单个会话或文件。</p>
        <p>若自动发现失败，在 PowerShell 中运行下方命令，按提示粘贴 Logs 完整路径，再从同一窗口启动记牌器。</p>
        <code>$env:HS_LOGS_DIR = Read-Host 'Logs 目录'</code>
        <p>指定后只读该目录。要恢复自动发现，请在没有设置这个变量的窗口重新启动。</p>
      </details>
      <button onClick={refresh} aria-label="刷新记牌状态"><RefreshCw /> 刷新</button>
    </div>
  </>
}

function catalogReady({ catalog, deck }: Diagnostics) {
  return catalog.total > 0 && !deck.missing && !deck.ambiguous
}

function CatalogStatus({ data }: SetupProps) {
  if (!data) return <>
    <h2>本地卡库</h2>
    <p>服务连接后可提交导入。</p>
  </>
  const { catalog, deck } = data
  const patch = catalog.mixed ? '多个版本'
    : !catalog.patch || catalog.patch === 'unknown' || /[\\/]/.test(catalog.patch) ? '版本未知' : catalog.patch
  const ready = catalogReady(data)
  return <>
    <h2>本地卡库 {!ready && <span data-warning={catalog.total > 0}
      title={!catalog.total ? patch : undefined}>{catalog.total ? '待核对' : '待导入'}</span>}</h2>
    {catalog.total ? <b>{catalog.total} 张 · {patch}</b>
      : <p>没有卡表也能看双方数量。导入后可识别牌名和费用。</p>}
    {!!catalog.total && !ready && <p>按副本映射 {deck.mapped}
      {deck.missing > 0 && ` · 缺失 ${deck.missing}`}
      {deck.ambiguous > 0 && ` · 冲突 ${deck.ambiguous}`}</p>}
    {!!catalog.total && deck.missing > 0 && <p>请导入与当前游戏版本一致的卡表。</p>}
    {deck.ambiguous > 0 && <p>卡牌编号冲突，请核对本地卡库的重复映射。</p>}
  </>
}

function DeckStatus({ data }: SetupProps) {
  if (!data) return <>
    <h2>本局套牌</h2>
    <p>等待本机服务，精确概率暂停。</p>
  </>
  const { deck, logs } = data
  if (deck.manual_reference) return <>
    <h2>本局套牌 <span data-warning="true">精确概率暂停</span></h2>
    <b>已手选 · 余牌仅供参考</b>
    <p>悬浮窗按可核对的记录估算。打开「粘贴套牌码」可恢复自动识别。</p>
  </>
  const phase = logState(logs)
  const ready = catalogReady(data)
  const ended = showGameEnd(phase, logs)
  const exact = !ended && ready && deck.exact && deck.complete && phase === 'live'
  return <>
    <h2>本局套牌 <span data-warning={!ended && !exact && deck.received > 0}>
      {exact ? '精确概率可用' : '精确概率暂停'}</span></h2>
    {!!deck.received && <b>牌表 {deck.received}/{deck.expected ?? '待确认'}{!deck.complete && ' · 待补全'}</b>}
    {exact ? <details>
      <summary>概率说明</summary>
      <p>有余牌时显示下一抽和未来 2 至 10 抽的均匀抽取概率。</p>
    </details> : <p>
      {ended ? '下一局开始后重新核对套牌。'
      : !deck.received ? '选择套牌并排队后自动识别，仅编辑不会切换。'
      : !ready ? '卡表缺失或有冲突，暂不计算逐牌概率。'
      : !deck.complete ? '等待完整牌表。若持续缺失，请重新选择套牌并排队。'
      : perspectiveWait(phase, logs) ? '确认己方后再核对余牌和抽牌概率。'
      : phase !== 'live' ? '等待日志同步和有效对局。'
      : deck.unknown_transfer ? '转手的牌尚未确认，暂停逐牌计数和概率。核实后自动恢复。'
      : '换牌结束并收到行动选项后，仍需核对牌库组成。核实后恢复逐牌数量和概率。'}</p>}
  </>
}

export function DiagnosticsSummary({ data, api = '', refresh }: SetupProps & { api?: string }) {
  return <section className="setup-grid" aria-label="记牌准备">
    <div className="setup-step"><LogSetup data={data} refresh={refresh} /></div>
    <div className="setup-step">
      <CatalogStatus data={data} />
      {/* Preserve the selected file, pending import and result across failed polls. */}
      <CardImport api={api} onImported={refresh} disabled={!data} />
    </div>
    <div className="setup-step"><DeckStatus data={data} /></div>
  </section>
}

export function AppMark({ size = 38 }: { size?: number }) {
  return <svg aria-hidden="true" viewBox="0 0 48 48" width={size} height={size} fill="none">
    <rect x="2" y="11" width="25" height="32" rx="5" transform="rotate(-12 2 11)" fill="var(--selected)" opacity=".48" />
    <rect x="19" y="4" width="25" height="34" rx="5" transform="rotate(7 19 4)"
      fill="var(--selected)" stroke="var(--canvas)" strokeWidth="2" />
    <path d="m30 13 6 10-9 8-5-10Z" fill="var(--on-selected)" />
  </svg>
}

export function StartupDiagnostics({ api, controls }: {
  api: string; controls: React.ReactNode
}) {
  const [data, setData] = useState<Diagnostics | null>()
  const [attempt, retry] = useState(0)
  useEffect(() => watchDiagnostics(api, setData), [api, attempt])
  return <>
    <header className="setup-title">
      <div className="app-name">
        <AppMark />
        <div>
          <div className="app-identity">
            <span>HS Copilot</span>
            <span className="service-state" role="status" data-online={!!data}>
              {data === undefined ? '连接中' : data ? '本机服务在线' : '本机服务离线'}
            </span>
          </div>
          <h1>构筑记牌器</h1>
        </div>
      </div>
      {controls}
    </header>
    <DiagnosticsSummary data={data} api={api} refresh={() => retry(n => n + 1)} />
  </>
}
