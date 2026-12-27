import { readFileSync } from 'node:fs'
import { expect, it } from 'vitest'

const read = file => readFileSync(new URL(file, import.meta.url), 'utf8')
const theme = read('../src/theme.css')
const palette = css => Object.fromEntries([...css.matchAll(/--([\w-]+):\s*(#[\da-f]{6});/gi)]
  .map(([, name, hex]) => [name, hex]))
const base = palette(theme.match(/:root\s*\{([^}]+)\}/)[1])
const colors = { ...base, ...palette(theme.match(/main\.overlay\s*\{\s*--[^}]+\}/)[0]) }

it('uses the same window background before and after the dashboard loads', () => {
  expect(read('../index.html')).toContain(`name="theme-color" content="${base.canvas}"`)
  expect(read('../electron/main.cjs')).toContain(`backgroundColor: '${base.canvas}'`)
})

// Simulate the entire overlay composited over a dark or bright play area.
function luminance(hex, opacity, scene) {
  const channels = hex.slice(1).match(/../g).map(pair => {
    const c = opacity * parseInt(pair, 16) / 255 + (1 - opacity) * scene
    return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4
  })
  return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]
}

it.each([
  ['ink', 'canvas'], ['subtle', 'canvas'], ['subtle', 'surface'],
  ['self', 'surface'], ['opponent', 'surface'], ['secondary', 'raised'],
  ['mana-ink', 'mana'], ['self', 'self-bg'], ['opponent', 'opponent-bg'],
  ['unit', 'surface'], ['spell', 'surface'], ['opponent', 'canvas'],
  ['unit', 'multiple'], ['spell', 'multiple'], ['self', 'multiple'], ['opponent', 'multiple'],
  ['copies', 'multiple'], ['copies', 'canvas'], ['copies', 'hover'],
  ['unit', 'hover'], ['spell', 'hover'], ['self', 'hover'], ['opponent', 'hover'],
  ['secondary', 'self-bg'], ['secondary', 'opponent-bg'], ['link', 'hover'],
  ['muted', 'hover'], ['link', 'raised'], ['link', 'accent-dark'],
  ['draw', 'draw-bg'], ['problem', 'alert-bg'], ['on-selected', 'selected'],
])('keeps %s legible on %s at full and 0.8 opacity', (text, surface) => {
  for (const [opacity, scene] of [[1, 0], [0.8, 0], [0.8, 1]]) {
    const a = luminance(colors[text], opacity, scene)
    const b = luminance(colors[surface], opacity, scene)
    expect((Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05)).toBeGreaterThanOrEqual(4.5)
  }
})
