const path = require('path')
const { pathToFileURL } = require('url')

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
function overlayBounds(area, current, zoom = 1) {
  const width = Math.min(Math.round(420 * zoom), area.width)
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
  getPythonExecutable, getRuntimeDirectories, rendererUrl, overlayBounds, ignoreOverlayMouse, canSendAnalysis,
}
