const { app, BrowserWindow, dialog, globalShortcut, ipcMain, screen } = require('electron')
const { spawn } = require('child_process')
const { createServer } = require('node:net')
const fs = require('fs')
const path = require('path')
const {
  getPythonExecutable, getRuntimeDirectories, rendererUrl, ignoreOverlayMouse, canSendAnalysis,
  launchEnvironment, waitForTracker,
} = require('./runtime-paths.cjs')
const {
  readPreferences, writePreferences, updatePreferences, overlayPlacement, watchOverlayMoves,
} = require('./overlay-preferences.cjs')

let overlay
let dashboard
let backendProcess
let appQuitting = false
let backendRestarts = 0
let backendRestartTimer
let backendStableTimer
let preferences
let preferencesSaved = true
let preferencesRevision = 0
let hovering = false
let wideOverlay = false
let analysisEnabled = false
let analysisRegistered = false
let rivalRegistered = false
let coachRequest

function resourceRoot() {
  return app.isPackaged ? process.resourcesPath : path.resolve(__dirname, '..', '..')
}

function runtimeDirectories() {
  return getRuntimeDirectories({
    isPackaged: app.isPackaged,
    userDataPath: app.getPath('userData'),
    projectRoot: resourceRoot(),
    env: process.env,
  })
}

function logDirectory() {
  return runtimeDirectories().logs
}

function rotateLog(logPath, maxBytes = 5 * 1024 * 1024) {
  try {
    if (!fs.existsSync(logPath) || fs.statSync(logPath).size < maxBytes) return
    const rotatedPath = `${logPath}.1`
    if (fs.existsSync(rotatedPath)) fs.unlinkSync(rotatedPath)
    fs.renameSync(logPath, rotatedPath)
  } catch (error) {
    console.error(`日志轮转失败：${error.message}`)
  }
}

function log(message) {
  try {
    const directory = logDirectory()
    fs.mkdirSync(directory, { recursive: true })
    const logPath = path.join(directory, 'electron.log')
    rotateLog(logPath)
    fs.appendFileSync(logPath, `[${new Date().toISOString()}] ${message}\n`)
  } catch {
    // Diagnostics must not interrupt child shutdown or the startup error path.
    console.warn('无法写入应用日志')
  }
}

function trackerPortAvailable() {
  // Avoid starting a second writer against the same profile. This preflight
  // alone cannot prove ownership, so also verify the new service after spawn.
  return new Promise(resolve => {
    const probe = createServer(socket => socket.destroy())
    probe.once('error', () => resolve(false))
    probe.listen(8765, '127.0.0.1', () => probe.close(() => resolve(true)))
  })
}

function startBackend(env) {
  if (backendProcess && backendProcess.exitCode === null) return

  const root = resourceRoot()
  const python = getPythonExecutable({ isPackaged: app.isPackaged, resourceRoot: root })
  const backendDirectory = path.join(root, 'backend')
  const backendLogDirectory = logDirectory()
  fs.mkdirSync(backendLogDirectory, { recursive: true })

  if (!fs.existsSync(python)) {
    log(`未启动后端：找不到 Python 解释器 ${python}`)
    return
  }
  if (!fs.existsSync(backendDirectory)) {
    log(`未启动后端：找不到后端目录 ${backendDirectory}`)
    return
  }

  const backendLogPath = path.join(backendLogDirectory, 'backend.log')
  rotateLog(backendLogPath)
  const dataDirectory = runtimeDirectories().data
  fs.mkdirSync(dataDirectory, { recursive: true })
  // Keep local search terms out of the desktop access log. Preserve error logs.
  const args = ['-B', '-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', '8765', '--no-access-log']
  if (env.HS_COPILOT_TRACKER_SESSION) args.push('--workers', '1')
  const logFd = fs.openSync(backendLogPath, 'a')
  try {
    backendProcess = spawn(python, args, {
      cwd: backendDirectory,
      env: { ...env, HS_COPILOT_ROOT: root, HS_COPILOT_DATA_DIR: dataDirectory, PYTHONPATH: backendDirectory },
      windowsHide: true,
      stdio: ['ignore', logFd, logFd],
    })
  } finally {
    fs.closeSync(logFd)
  }
  if (typeof clearTimeout === 'function' && backendStableTimer) clearTimeout(backendStableTimer)
  if (typeof setTimeout === 'function') {
    backendStableTimer = setTimeout(() => { backendRestarts = 0 }, 60_000)
    backendStableTimer.unref?.()
  }
  backendProcess.on('error', error => log(`后端启动失败：${error.message}`))
  backendProcess.on('exit', (code, signal) => {
    if (typeof clearTimeout === 'function' && backendStableTimer) clearTimeout(backendStableTimer)
    log(`后端已退出：code=${code ?? 'null'}, signal=${signal ?? 'null'}`)
    backendProcess = undefined
    // A tracker launch must not reconnect the windows to another service.
    if (env.HS_COPILOT_TRACKER_SESSION && dashboard && !dashboard.isDestroyed()) {
      app.quit()
      return
    }
    if (!appQuitting && !env.HS_COPILOT_TRACKER_SESSION && code !== 0 && backendRestarts < 3 && typeof setTimeout === 'function') {
      backendRestarts++
      log(`尝试自动重启后端（第 ${backendRestarts}/3 次）`)
      backendRestartTimer = setTimeout(() => {
        if (!appQuitting) startBackend(env)
      }, 2000 * backendRestarts)
    }
  })
  log(`已启动后端 PID ${backendProcess.pid}`)
}

function stopBackend() {
  if (typeof clearTimeout === 'function') {
    clearTimeout(backendRestartTimer)
    clearTimeout(backendStableTimer)
  }
  if (!backendProcess?.pid || backendProcess.exitCode !== null || backendProcess.killed) return
  log(`正在停止后端 PID ${backendProcess.pid}`)
  backendProcess.kill()
}

function appUrl(route) {
  return rendererUrl({ isPackaged: app.isPackaged, dev: process.env.HS_DEV, appPath: app.getAppPath() }, route)
}

function applyInteraction() {
  if (!overlay || overlay.isDestroyed()) return
  overlay.setIgnoreMouseEvents(ignoreOverlayMouse(preferences.locked, hovering), { forward: true })
}

function syncShortcut() {
  const ready = () => canSendAnalysis(overlay, analysisEnabled, appUrl('overlay'))
  if (ready()) {
    if (!analysisRegistered) {
      analysisRegistered = globalShortcut.register('Alt+A', () => {
        if (ready()) overlay.webContents.send('analyze')
      })
    }
  } else if (analysisRegistered) {
    globalShortcut.unregister('Alt+A')
    analysisRegistered = false
  }
  const rivalReady = () => !!overlay && !overlay.isDestroyed() && overlay.isVisible() &&
    !overlay.isMinimized() && !overlay.webContents.isDestroyed() &&
    !overlay.webContents.isLoadingMainFrame() && overlay.webContents.getURL() === appUrl('overlay')
  if (rivalReady()) {
    if (!rivalRegistered) {
      rivalRegistered = globalShortcut.register('Alt+O', () => {
        if (rivalReady()) overlay.webContents.send('toggle-rival')
      })
    }
  } else if (rivalRegistered) {
    globalShortcut.unregister('Alt+O')
    rivalRegistered = false
  }
}

function placement() {
  const baseWidth = wideOverlay ? 680 : 420
  const saved = preferences.position
  const display = saved
    ? screen.getDisplayMatching({ ...saved, width: Math.round(420 * preferences.scale / 100),
        height: Math.round(720 * preferences.scale / 100) })
    : dashboard && !dashboard.isDestroyed() && !dashboard.isMinimized()
      ? screen.getDisplayMatching(dashboard.getBounds()) : screen.getPrimaryDisplay()
  return overlayPlacement(display.workArea, preferences, baseWidth)
}

function fitOverlay() {
  if (!overlay || overlay.isDestroyed() || overlay.isMinimized()) return
  const { bounds, zoom } = placement()
  const current = overlay.getBounds()
  if (Object.keys(bounds).some(key => current[key] !== bounds[key])) overlay.setBounds(bounds)
  overlay.setOpacity(preferences.opacity / 100)
  overlay.webContents.setZoomFactor(zoom)
}

function preferenceState() {
  const { scale, font, opacity, locked } = preferences
  return { scale, font, opacity, locked, revision: preferencesRevision, saved: preferencesSaved }
}

function applyPreferences(next) {
  preferences = next
  preferencesRevision++
  fitOverlay()
  applyInteraction()
  preferencesSaved = writePreferences(runtimeDirectories().preferences, preferences)
  for (const [window, route] of [[dashboard, 'dashboard'], [overlay, 'overlay']]) {
    if (window && !window.isDestroyed() && !window.webContents.isDestroyed() &&
        window.webContents.getURL() === appUrl(route)) {
      window.webContents.send('overlay-preferences-changed', preferenceState())
    }
  }
  return preferenceState()
}

function fromOverlay(event) {
  return overlay && !overlay.isDestroyed() && event.sender === overlay.webContents &&
    event.senderFrame && event.senderFrame === overlay.webContents.mainFrame &&
    event.senderFrame.url === appUrl('overlay')
}

function createOverlay() {
  const { bounds, zoom } = placement()
  const window = new BrowserWindow({
    ...bounds,
    opacity: preferences.opacity / 100,
    frame: false,
    transparent: true,
    alwaysOnTop: true,
    resizable: false,
    show: false,
    webPreferences: {
      preload: path.join(__dirname, 'preload.cjs'), contextIsolation: true, sandbox: true,
      zoomMode: 'isolated', zoomFactor: zoom,
    },
  })
  overlay = window
  const reset = () => {
    if (overlay !== window) return
    hovering = false
    wideOverlay = false
    analysisEnabled = false
    applyInteraction()
    syncShortcut()
  }
  reset()
  window.webContents.on('did-start-navigation', (event) => {
    if (event.isMainFrame) reset()
  })
  window.webContents.on('render-process-gone', reset)
  window.webContents.on('did-finish-load', syncShortcut)
  window.webContents.on('did-finish-load', fitOverlay)
  watchOverlayMoves(window, position => {
    if (window === overlay) applyPreferences({ ...preferences, position })
  })
  window.on('hide', () => {
    hovering = false
    applyInteraction()
  })
  for (const event of ['show', 'restore', 'hide', 'minimize']) window.on(event, syncShortcut)
  window.on('restore', fitOverlay)
  window.on('closed', () => {
    if (overlay !== window) return
    overlay = undefined
    wideOverlay = false
    analysisEnabled = false
    syncShortcut()
  })
  void window.loadURL(appUrl('overlay'))
  return window
}

function showOverlay() {
  const window = overlay && !overlay.isDestroyed() ? overlay : createOverlay()
  if (window.isMinimized()) window.restore()
  fitOverlay()
  window.showInactive()
}

function toggleOverlay() {
  if (overlay && !overlay.isDestroyed() && overlay.isVisible() && !overlay.isMinimized()) overlay.hide()
  else showOverlay()
}

function dashboardIconPath() {
  const iconPath = app.isPackaged
    ? path.join(resourceRoot(), 'build', 'icon.ico')
    : path.join(__dirname, '..', 'build', 'icon.ico')
  return fs.existsSync(iconPath) ? iconPath : undefined
}

function createWindows() {
  dashboard = new BrowserWindow({
    width: 1280,
    height: 820,
    backgroundColor: '#1d1d1f',
    show: true,
    icon: dashboardIconPath(),
    webPreferences: { preload: path.join(__dirname, 'preload.cjs'), contextIsolation: true, sandbox: true },
  })
  dashboard.webContents.on('did-start-navigation', () => coachRequest?.controller.abort())
  dashboard.webContents.on('render-process-gone', () => coachRequest?.controller.abort())
  void dashboard.loadURL(appUrl('dashboard'))
  dashboard.on('closed', () => {
    coachRequest?.controller.abort()
    dashboard = undefined
    app.quit()
  })
}

app.whenReady().then(async () => {
  const env = launchEnvironment(process.env, process.argv)
  const session = env.HS_COPILOT_TRACKER_SESSION
  if (session && !await trackerPortAvailable()) throw new Error('Port unavailable')
  startBackend(env)
  if (session) {
    const running = () => !!backendProcess?.pid && backendProcess.exitCode === null
    if (!await waitForTracker(session, running)) throw new Error('Tracker startup not confirmed')
  }
  const directory = runtimeDirectories().preferences
  try { fs.mkdirSync(directory, { recursive: true }) } catch { preferencesSaved = false }
  preferences = readPreferences(directory)
  createWindows()
  for (const event of ['display-added', 'display-removed', 'display-metrics-changed']) {
    screen.on(event, fitOverlay)
  }
  globalShortcut.register('Alt+H', toggleOverlay)
  globalShortcut.register('Alt+L', () => {
    if (!overlay || overlay.isDestroyed() || !overlay.isVisible() || overlay.isMinimized()) return
    applyPreferences({ ...preferences, locked: !preferences.locked })
  })
}).catch(() => {
  appQuitting = true
  const tracker = process.argv.includes('--tracker-only')
  const message = tracker
    ? '无法确认本次纯记牌服务。请退出其他 HS Copilot 实例，检查本机端口 8765 和启动日志后重试。'
    : '应用启动失败。请检查数据目录、日志目录及启动日志后重试。'
  try {
    stopBackend()
    log(message)
    dialog.showErrorBox(tracker ? '纯记牌启动失败' : 'HS Copilot', message)
  } finally {
    app.quit()
  }
})

function fromDashboard(event) {
  return dashboard && !dashboard.isDestroyed() && event.sender === dashboard.webContents &&
    event.senderFrame && event.senderFrame === dashboard.webContents.mainFrame &&
    event.senderFrame.url === appUrl('dashboard')
}

ipcMain.handle('overlay-preferences', (event, change) => {
  if (change === undefined && (fromDashboard(event) || fromOverlay(event))) return preferenceState()
  if (!fromDashboard(event)) throw new Error('请从本机控制台修改悬浮窗设置')
  const next = updatePreferences(preferences, change)
  if (!next) throw new Error('悬浮窗设置无效')
  return applyPreferences(next)
})

ipcMain.handle('coach-log', async (event, id, data, game, serviceId, modeEpoch) => {
  if (!fromDashboard(event) || !Number.isSafeInteger(id) || id <= 0 ||
      !(data instanceof ArrayBuffer) || !data.byteLength || data.byteLength > 16 * 1024 * 1024 ||
      !Number.isSafeInteger(game) || game <= 0 || !Number.isSafeInteger(modeEpoch) || modeEpoch < 0 ||
      typeof serviceId !== 'string' || !/^[0-9a-f]{32}$/.test(serviceId)) return null
  coachRequest?.controller.abort()
  const controller = new AbortController()
  coachRequest = { id, controller }
  const timer = setTimeout(() => controller.abort(), 30000)
  try {
    const response = await fetch('http://127.0.0.1:8765/api/coach/log', {
      method: 'POST', body: data, redirect: 'error', signal: controller.signal,
      headers: {
        'Content-Type': 'application/octet-stream', 'X-Local-Coach': serviceId,
        'X-Mode-Epoch': String(modeEpoch), 'X-Game-Number': String(game),
      },
    })
    if (!response.ok) return null
    const result = await response.json()
    return !controller.signal.aborted && fromDashboard(event) ? result : null
  } catch {
    return null
  } finally {
    clearTimeout(timer)
    if (coachRequest?.controller === controller) coachRequest = undefined
  }
})

ipcMain.on('cancel-coach', (event, id) => {
  if (fromDashboard(event) && coachRequest && coachRequest.id === id) coachRequest.controller.abort()
})

ipcMain.handle('deck-reference', async (event, change) => {
  const writing = change !== undefined
  const allowed = () => fromDashboard(event) || (!writing && fromOverlay(event))
  if (!allowed()) return null
  if (writing && (!change || Object.keys(change).length !== 3 ||
      typeof change.service_id !== 'string' || !/^[0-9a-f]{32}$/.test(change.service_id) ||
      !Number.isSafeInteger(change.state_revision) || change.state_revision < 0 ||
      (change.deckstring !== null && (typeof change.deckstring !== 'string' ||
        change.deckstring.length > 1024 || !/^AA[A-Za-z0-9+/]+={0,2}$/.test(change.deckstring))))) return null
  try {
    const response = await fetch('http://127.0.0.1:8765/api/tracker/reference', {
      redirect: 'error', cache: 'no-store', signal: AbortSignal.timeout(3000),
      headers: { 'Content-Type': 'application/json', 'X-Local-Reference': 'local' },
      ...(writing ? { method: 'POST', body: JSON.stringify(change) } : {}),
    })
    if (!response.ok && ![409, 422].includes(response.status)) return null
    const result = await response.json()
    return allowed() ? { ok: response.ok, result } : null
  } catch {
    return null
  }
})

async function dashboardHistory(event, path, body) {
  if (!fromDashboard(event)) throw new Error('Invalid history request')
  const response = await fetch('http://127.0.0.1:8765/api/tracker/history' + path, {
    redirect: 'error', cache: 'no-store', signal: AbortSignal.timeout(3500),
    headers: { 'Content-Type': 'application/json', 'X-Local-History': 'local' },
    ...(body === undefined ? {} : { method: 'POST', body: JSON.stringify(body) }),
  })
  if (!response.ok) throw new Error('History unavailable')
  const result = await response.json()
  if (!fromDashboard(event)) throw new Error('Invalid history request')
  return result
}

ipcMain.handle('local-history', (event, enabled, matchups, versions, times) => {
  const details = [matchups, versions, times].filter(value => value !== undefined)
  if ((enabled !== undefined && typeof enabled !== 'boolean') ||
      details.length > 1 || details.some(value => enabled !== true || typeof value !== 'boolean')) {
    throw new Error('Invalid history request')
  }
  return dashboardHistory(event, '', enabled === undefined ? undefined : { enabled, matchups, versions, times })
})

function validHistoryDeck(code) {
  return typeof code === 'string' && code.length <= 1024 && /^AA[A-Za-z0-9+/]+={0,2}$/.test(code)
}

ipcMain.handle('version-history', (event, deckstring) => {
  if (!validHistoryDeck(deckstring)) throw new Error('Invalid deck code')
  return dashboardHistory(event, '/version', { deckstring })
})

function validHistoryFilter(key, value) {
  if (typeof value !== 'string') return false
  switch (key) {
    case 'deckstring': return validHistoryDeck(value)
    case 'since':
    case 'until': {
      if (!/^\d{4}-\d{2}-\d{2}$/.test(value) || value.startsWith('0000')) return false
      const day = new Date(value)
      return Number.isFinite(day.getTime()) && day.toISOString().slice(0, 10) === value
    }
    case 'period': return ['night', 'morning', 'afternoon', 'evening', 'unknown'].includes(value)
    case 'own':
    case 'opponent':
      return ['DEATHKNIGHT', 'DEMONHUNTER', 'DRUID', 'HUNTER', 'MAGE', 'PALADIN', 'PRIEST',
        'ROGUE', 'SHAMAN', 'WARLOCK', 'WARRIOR', 'unknown'].includes(value)
    case 'first': return ['first', 'second', 'unknown'].includes(value)
    case 'format': return ['standard', 'wild', 'classic', 'twist', 'unknown'].includes(value)
    case 'game_type': return ['ranked', 'casual', 'arena', 'brawl', 'vs_ai', 'friendly', 'unknown'].includes(value)
    default: return false
  }
}

ipcMain.handle('filtered-history', (event, filters) => {
  if (!filters || typeof filters !== 'object' || Array.isArray(filters) ||
      Object.prototype.toString.call(filters) !== '[object Object]' ||
      !Object.entries(filters).every(([key, value]) => validHistoryFilter(key, value)) ||
      (filters.since && filters.until && filters.since > filters.until) ||
      (filters.period === 'unknown' && (filters.since || filters.until))) {
    throw new Error('Invalid history filters')
  }
  return dashboardHistory(event, '/filter', filters)
})

const DEBUG_CATEGORIES = new Set(['deck', 'hand', 'counter', 'secret', 'board', 'other'])

ipcMain.handle('tracker-debug', async (event, req) => {
  const allowed = () => fromDashboard(event) || fromOverlay(event)
  if (!allowed()) throw new Error('Invalid debug request')
  let pathSuffix = ''
  let body
  if (req === undefined) {
    pathSuffix = ''
  } else if (req && typeof req === 'object' && !Array.isArray(req) &&
      Object.prototype.toString.call(req) === '[object Object]') {
    const keys = Object.keys(req)
    if (req.action === 'status' && keys.length === 1) {
      pathSuffix = ''
    } else if (req.action === 'toggle' && keys.length === 2 && typeof req.enabled === 'boolean') {
      pathSuffix = ''
      body = { enabled: req.enabled }
    } else if (req.action === 'mark' && keys.length === 3 &&
        typeof req.category === 'string' && DEBUG_CATEGORIES.has(req.category) &&
        typeof req.note === 'string' && req.note.length <= 400) {
      pathSuffix = '/mark'
      body = { category: req.category, note: req.note }
    } else {
      throw new Error('Invalid debug request')
    }
  } else {
    throw new Error('Invalid debug request')
  }
  const response = await fetch('http://127.0.0.1:8765/api/tracker/debug' + pathSuffix, {
    redirect: 'error', cache: 'no-store', signal: AbortSignal.timeout(4500),
    headers: { 'Content-Type': 'application/json', 'X-Local-Debug': 'local' },
    ...(body === undefined ? {} : { method: 'POST', body: JSON.stringify(body) }),
  })
  const result = await response.json().catch(() => null)
  if (!allowed()) throw new Error('Invalid debug request')
  return { ok: response.ok, status: response.status, result }
})

ipcMain.handle('import-cards', async (event, body) => {
  if (!fromDashboard(event) || typeof body !== 'string') throw new Error('Invalid import request')
  const response = await fetch('http://127.0.0.1:8765/api/knowledge/cards/import', {
    method: 'POST', body, redirect: 'error',
    headers: { 'Content-Type': 'application/json', 'X-Card-Import': 'local' },
  })
  return { ok: response.ok, result: await response.json() }
})

ipcMain.on('open-dashboard', () => {
  if (!dashboard || dashboard.isDestroyed()) return
  dashboard.show()
  dashboard.focus()
})
ipcMain.on('toggle-overlay', toggleOverlay)
ipcMain.on('minimize-overlay', () => overlay?.minimize())
ipcMain.on('close-overlay', () => overlay?.close())
ipcMain.on('set-ignore-mouse-events', (event, ignore) => {
  if (!fromOverlay(event)) return
  hovering = ignore === false
  applyInteraction()
})
ipcMain.on('set-overlay-wide', (event, wide) => {
  if (!fromOverlay(event)) return
  const next = wide === true
  if (wideOverlay !== next) {
    wideOverlay = next
    fitOverlay()
  }
})
ipcMain.on('set-analysis-enabled', (event, enabled) => {
  if (!fromOverlay(event)) return
  analysisEnabled = enabled === true
  syncShortcut()
})

app.on('will-quit', () => {
  appQuitting = true
  if (typeof clearTimeout === 'function') {
    clearTimeout(backendRestartTimer)
    clearTimeout(backendStableTimer)
  }
  globalShortcut.unregisterAll()
  ipcMain.removeAllListeners()
  stopBackend()
})
