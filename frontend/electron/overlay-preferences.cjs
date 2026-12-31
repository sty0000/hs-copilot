const fs = require('node:fs')
const path = require('node:path')
const { overlayBounds } = require('./runtime-paths.cjs')

const defaults = { scale: 100, font: 12, opacity: 100, locked: false, position: null }
const fields = {
  scale: [80, 90, 100, 110, 125],
  font: [12, 13, 14],
  opacity: [60, 70, 80, 90, 100],
  locked: [false, true],
}

function record(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
}

function valid(prefs) {
  if (!record(prefs) || Object.keys(prefs).length !== 5 || !Object.hasOwn(prefs, 'position')) return false
  const { position } = prefs
  return Object.entries(fields).every(([key, choices]) => Object.hasOwn(prefs, key) && choices.includes(prefs[key])) &&
    (position === null || (record(position) && Object.keys(position).length === 2 &&
      ['x', 'y'].every(k => Object.hasOwn(position, k) && Number.isInteger(position[k]) &&
        position[k] >= -2147483648 && position[k] <= 2147483647)))
}

function updatePreferences(prefs, patch) {
  if (patch === 'reset') return { ...defaults }
  // Only a native window move may set the position.
  if (!record(patch) || !Object.keys(patch).length || !Object.keys(patch).every(k => Object.hasOwn(fields, k))) return null
  const next = { ...prefs, ...patch }
  return valid(next) ? next : null
}

function overlayPlacement(area, prefs, baseWidth = 420) {
  // The OS has already applied display scaling. Keep 320 CSS pixels on narrow work areas.
  const zoom = Math.min(prefs.scale / 100, area.width / 320)
  return { bounds: overlayBounds(area, prefs.position, zoom, baseWidth), zoom }
}

function watchOverlayMoves(window, save) {
  // A programmatic clamp may emit moved, but only a drag emits will-move.
  let dragging = false
  window.on('will-move', () => { dragging = true })
  for (const event of ['hide', 'minimize']) window.on(event, () => { dragging = false })
  window.on('moved', () => {
    if (!dragging) return
    dragging = false
    if (window.isDestroyed() || window.isMinimized() || !window.isVisible()) return
    const { x, y } = window.getBounds()
    save({ x, y })
  })
}

function regular(stat) {
  return stat?.isFile() && stat.nlink === 1n && stat.size <= 4096n
}

function withFile(dir, writing, action) {
  // Use the already-created app data directory. Reject links, including parent junctions.
  if (!path.isAbsolute(dir)) return
  const filename = path.join(dir, 'overlay-preferences.v1.json')
  for (let parent = path.dirname(filename); parent !== path.dirname(parent); parent = path.dirname(parent)) {
    if (!fs.lstatSync(parent).isDirectory()) return
  }
  const before = fs.lstatSync(filename, { bigint: true, throwIfNoEntry: false })
  if (before ? !regular(before) : !writing) return
  // Never truncate at open. Check the actual handle before reading or writing.
  const fd = fs.openSync(filename, !before ? 'wx' : writing ? 'r+' : 'r', 0o600)
  try {
    const opened = fs.fstatSync(fd, { bigint: true })
    const current = fs.lstatSync(filename, { bigint: true })
    if (regular(opened) && [current, before ?? current].every(stat =>
      regular(stat) && stat.dev === opened.dev && stat.ino === opened.ino)) return action(fd)
  } finally {
    fs.closeSync(fd)
  }
}

function readPreferences(dir) {
  try {
    const prefs = withFile(dir, false, fd => JSON.parse(fs.readFileSync(fd, 'utf8')))
    if (valid(prefs)) return prefs
  } catch { /* Damaged settings must not prevent access to the dashboard. */ }
  return { ...defaults }
}

function writePreferences(dir, prefs) {
  if (!valid(prefs)) return false
  try {
    return withFile(dir, true, fd => {
      const data = JSON.stringify(prefs)
      fs.writeFileSync(fd, data)
      fs.ftruncateSync(fd, Buffer.byteLength(data))
      return true
    }) === true
  } catch {
    return false
  }
}

module.exports = { readPreferences, writePreferences, updatePreferences, overlayPlacement, watchOverlayMoves }
