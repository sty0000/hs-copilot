const { contextBridge, ipcRenderer } = require('electron')
const analyzeListeners = new Map()
let nextListenerId = 0

contextBridge.exposeInMainWorld('hsCopilot', {
  importCards: (body) => ipcRenderer.invoke('import-cards', body),
  deckReference: (change) => ipcRenderer.invoke('deck-reference', change),
  trackerDebug: (request) => ipcRenderer.invoke('tracker-debug', request),
  localHistory: (enabled, matchups, versions, times) => ipcRenderer.invoke('local-history', enabled, matchups, versions, times),
  filteredHistory: filters => ipcRenderer.invoke('filtered-history', filters),
  versionHistory: code => ipcRenderer.invoke('version-history', code),
  overlayPreferences: (change) => ipcRenderer.invoke('overlay-preferences', change),
  onOverlayPreferences: (callback) => {
    const receive = (_event, state) => callback(state)
    ipcRenderer.on('overlay-preferences-changed', receive)
    return () => { ipcRenderer.removeListener('overlay-preferences-changed', receive) }
  },
  coachLog: (id, data, game, serviceId, modeEpoch) =>
    ipcRenderer.invoke('coach-log', id, data, game, serviceId, modeEpoch),
  cancelCoach: (id) => ipcRenderer.send('cancel-coach', id),
  openDashboard: () => ipcRenderer.send('open-dashboard'),
  toggleOverlay: () => ipcRenderer.send('toggle-overlay'),
  minimizeOverlay: () => ipcRenderer.send('minimize-overlay'),
  closeOverlay: () => ipcRenderer.send('close-overlay'),
  setIgnoreMouseEvents: (ignore) => ipcRenderer.send('set-ignore-mouse-events', Boolean(ignore)),
  setOverlayWide: (wide) => ipcRenderer.send('set-overlay-wide', Boolean(wide)),
  onToggleRival: (callback) => {
    const listener = () => callback()
    ipcRenderer.on('toggle-rival', listener)
    return () => { ipcRenderer.removeListener('toggle-rival', listener) }
  },
  setAnalysisEnabled: (enabled) => ipcRenderer.send('set-analysis-enabled', enabled === true),
  onAnalyze: (callback) => {
    const listenerId = ++nextListenerId
    const listener = () => callback()
    analyzeListeners.set(listenerId, listener)
    ipcRenderer.on('analyze', listener)
    return () => {
      const registered = analyzeListeners.get(listenerId)
      if (registered) ipcRenderer.removeListener('analyze', registered)
      analyzeListeners.delete(listenerId)
    }
  },
})
