const path = require('path')
const { pathToFileURL } = require('url')
const { randomUUID } = require('node:crypto')

function launchEnvironment(parent, argv) {
  const env = { ...parent }
  const tracker = argv.includes('--tracker-only')
  // Windows treats environment keys as case insensitive. Never reuse the
  // public service ID of an earlier process, including on a regular launch.
  for (const key of Object.keys(env)) {
    const name = key.toUpperCase()
    // A reloader or multiple workers would share the session ID but hold
    // independent adapters and mode switches.
    if (name === 'HS_COPILOT_TRACKER_SESSION' ||
        (tracker && (name === 'WEB_CONCURRENCY' || name.startsWith('UVICORN_')))) delete env[key]
  }
  if (tracker) env.HS_COPILOT_TRACKER_SESSION = randomUUID().replaceAll('-', '')
  return env
}

async function waitForTracker(session, running) {
  const deadline = performance.now() + 30000
  while (running() && performance.now() < deadline) {
    let response
    try {
      response = await fetch('http://127.0.0.1:8765/api/tracker/mode', {
        redirect: 'error', cache: 'no-store', signal: AbortSignal.timeout(1000),
      })
    } catch {
      // Uvicorn opens the socket after the service has initialized.
      await new Promise(resolve => setTimeout(resolve, 150))
      continue
    }
    if (!response.ok) return false
    const mode = await response.json().catch(() => null)
    return running() && mode?.service_id === session && mode.tracker_only === true && mode.mode_epoch === 0
  }
  return false
}

function rendererUrl({ isPackaged, dev, appPath }, route) {
  if (!isPackaged && dev === '1') return `http://127.0.0.1:5173/#/${route}`
  return pathToFileURL(path.join(appPath, 'dist', 'index.html')).href + '#/' + route
}

function getPythonExecutable({ isPackaged, resourceRoot }) {
  return isPackaged
    ? path.join(resourceRoot, 'python', 'python.exe')
    : path.join(resourceRoot, '.venv', 'Scripts', 'python.exe')
}

function getRuntimeDirectories({ isPackaged, userDataPath, projectRoot, env = {} }) {
  function directory(key, fallback) {
    const value = env[key]
    if (value === undefined) return fallback
    if (!path.isAbsolute(value) || (process.platform === 'win32' && !path.parse(value).root.includes(':'))) {
      throw new Error(`${key} must be an absolute local directory`)
    }
    return path.normalize(value)
  }
  const dirs = isPackaged ? {
    logs: path.join(userDataPath, 'logs'),
    data: path.join(userDataPath, 'data'),
  } : {
    logs: directory('HS_COPILOT_LOG_DIR', path.join(projectRoot, 'runtime', 'logs')),
    data: directory('HS_COPILOT_DATA_DIR', path.join(projectRoot, 'backend', 'data')),
  }
  // Development preferences belong to ignored runtime storage. Honour an
  // explicit isolated data directory for all application state.
  dirs.preferences = isPackaged || env.HS_COPILOT_DATA_DIR !== undefined
    ? dirs.data : path.join(projectRoot, 'runtime')
  if (env.HS_LOGS_DIR) {
    const gameLogs = directory('HS_LOGS_DIR')
    for (const dir of Object.values(dirs)) {
      const relative = path.relative(gameLogs, dir)
      if (relative !== '..' && !relative.startsWith('..' + path.sep) && !path.isAbsolute(relative)) {
        throw new Error('Keep application data and logs outside HS_LOGS_DIR')
      }
    }
  }
  return dirs
}

// Electron screen work areas and BrowserWindow bounds are already in DIPs.
function overlayBounds(area, current, zoom = 1, baseWidth = 420) {
  const width = Math.min(Math.round(baseWidth * zoom), area.width)
  const height = Math.min(Math.round(720 * zoom), area.height)
  const right = area.x + area.width - width
  const bottom = area.y + area.height - height
  return {
    width, height,
    x: Math.max(area.x, Math.min(current?.x ?? right, right)),
    y: Math.max(area.y, Math.min(current?.y ?? area.y, bottom)),
  }
}

function ignoreOverlayMouse(locked, hovering) {
  return locked || !hovering
}

function canSendAnalysis(window, enabled, url) {
  return enabled === true && !!window && !window.isDestroyed() && window.isVisible() &&
    !window.isMinimized() && !window.webContents.isDestroyed() &&
    !window.webContents.isLoadingMainFrame() && window.webContents.getURL() === url
}

module.exports = {
  launchEnvironment, waitForTracker,
  getPythonExecutable, getRuntimeDirectories, rendererUrl, overlayBounds, ignoreOverlayMouse, canSendAnalysis,
}
