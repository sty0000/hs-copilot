const { app, BrowserWindow, globalShortcut, ipcMain, screen } = require('electron')
const { spawn } = require('child_process')
const fs = require('fs')
const path = require('path')
const {
  getPythonExecutable, getRuntimeDirectories, rendererUrl, overlayBounds, ignoreOverlayMouse, canSendAnalysis,
} = require('./runtime-paths.cjs')

let overlay
let dashboard
let backendProcess
let passthroughLocked = false
let hovering = false
let analysisEnabled = false
let analysisRegistered = false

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
  const directory = logDirectory()
  fs.mkdirSync(directory, { recursive: true })
  const logPath = path.join(directory, 'electron.log')
  rotateLog(logPath)
  fs.appendFileSync(logPath, `[${new Date().toISOString()}] ${message}\n`)
}

function startBackend() {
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
  const logFd = fs.openSync(backendLogPath, 'a')
  const dataDirectory = runtimeDirectories().data
  fs.mkdirSync(dataDirectory, { recursive: true })
  backendProcess = spawn(python, ['-B', '-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', '8765'], {
    cwd: backendDirectory,
    env: { ...process.env, HS_COPILOT_ROOT: root, HS_COPILOT_DATA_DIR: dataDirectory, PYTHONPATH: backendDirectory },
    windowsHide: true,
    stdio: ['ignore', logFd, logFd],
  })
  backendProcess.on('error', error => log(`后端启动失败：${error.message}`))
  backendProcess.on('exit', (code, signal) => {
    log(`后端已退出：code=${code ?? 'null'}, signal=${signal ?? 'null'}`)
    backendProcess = undefined
  })
  log(`已启动后端 PID ${backendProcess.pid}`)
}

function stopBackend() {
  if (!backendProcess || backendProcess.exitCode !== null) return
  log(`正在停止后端 PID ${backendProcess.pid}`)
  backendProcess.kill()
}

function appUrl(route) {
  return rendererUrl({ isPackaged: app.isPackaged, dev: process.env.HS_DEV, appPath: app.getAppPath() }, route)
}

function applyInteraction() {
  if (!overlay || overlay.isDestroyed()) return
  overlay.setIgnoreMouseEvents(ignoreOverlayMouse(passthroughLocked, hovering), { forward: true })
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
}

function fitOverlay() {
  if (!overlay || overlay.isDestroyed() || overlay.isMinimized()) return
  const current = overlay.getBounds()
  const display = screen.getDisplayMatching(current)
  overlay.setBounds(overlayBounds(display.workArea, current))
}

function fromOverlay(event) {
  return overlay && !overlay.isDestroyed() && event.sender === overlay.webContents &&
    event.senderFrame && event.senderFrame === overlay.webContents.mainFrame &&
    event.senderFrame.url === appUrl('overlay')
}

function createOverlay() {
  const display = screen.getDisplayMatching(dashboard.getBounds())
  const window = new BrowserWindow({
    ...overlayBounds(display.workArea),
    frame: false,
    transparent: true,
    alwaysOnTop: true,
    resizable: false,
    show: false,
    webPreferences: { preload: path.join(__dirname, 'preload.cjs'), contextIsolation: true, sandbox: true },
  })
  overlay = window
  const reset = () => {
    if (overlay !== window) return
    hovering = false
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
  window.on('hide', () => {
    hovering = false
    applyInteraction()
  })
  for (const event of ['show', 'restore', 'hide', 'minimize']) window.on(event, syncShortcut)
  window.on('restore', fitOverlay)
  window.on('closed', () => {
    if (overlay !== window) return
    overlay = undefined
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
    show: true,
    icon: dashboardIconPath(),
    webPreferences: { preload: path.join(__dirname, 'preload.cjs'), contextIsolation: true, sandbox: true },
  })
  void dashboard.loadURL(appUrl('dashboard'))
  dashboard.on('closed', () => {
    dashboard = undefined
    app.quit()
  })
}

app.whenReady().then(() => {
  startBackend()
  createWindows()
  for (const event of ['display-added', 'display-removed', 'display-metrics-changed']) {
    screen.on(event, fitOverlay)
  }
  globalShortcut.register('Alt+H', toggleOverlay)
  globalShortcut.register('Alt+L', () => {
    if (!overlay || overlay.isDestroyed() || !overlay.isVisible() || overlay.isMinimized()) return
    passthroughLocked = !passthroughLocked
    applyInteraction()
  })
})

function fromDashboard(event) {
  return dashboard && !dashboard.isDestroyed() && event.sender === dashboard.webContents &&
    event.senderFrame && event.senderFrame === dashboard.webContents.mainFrame &&
    event.senderFrame.url === appUrl('dashboard')
}

ipcMain.handle('local-history', async (event, enabled) => {
  if (!fromDashboard(event) || (enabled !== undefined && typeof enabled !== 'boolean')) {
    throw new Error('Invalid history request')
  }
  const response = await fetch('http://127.0.0.1:8765/api/tracker/history', {
    redirect: 'error', signal: AbortSignal.timeout(3500),
    headers: { 'Content-Type': 'application/json', 'X-Local-History': 'local' },
    ...(enabled === undefined ? {} : { method: 'POST', body: JSON.stringify({ enabled }) }),
  })
  if (!response.ok) throw new Error('History unavailable')
  return response.json()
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
ipcMain.on('set-analysis-enabled', (event, enabled) => {
  if (!fromOverlay(event)) return
  analysisEnabled = enabled === true
  syncShortcut()
})

app.on('will-quit', () => {
  globalShortcut.unregisterAll()
  ipcMain.removeAllListeners()
  stopBackend()
})
