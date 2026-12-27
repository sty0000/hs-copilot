import React from 'react'

// The star and the skyline distinguish spells and minions. Alternate crops
// and palettes give adjacent cards landmarks without implying rarity or cost.
const comet = <g>
  <rect width="96" height="24" fill="#223758" />
  <path fill="#305985" d="M18 0L66 9 49 3 81 10 96 1V24H29Z" />
  <path fill="#76b0d9" d="M31 3L69 12 47 1 88 19 59 15 72 23Z" />
  <path fill="#def3ff" d="M73 5L76 12 86 16 76 17 73 23 71 17 60 11 71 13Z" />
  <path fill="#a2d2ff" d="M34 10l19 6-8 2ZM51 19l8 1-4 3ZM82 3l7 3-6 2Z" />
</g>
const pass = <g>
  <rect width="96" height="24" fill="#806286" />
  <path fill="#ebb488" d="M0 10L65 5 57 7 96 6V24H0Z" />
  <path fill="#795870" d="M0 14L48 6 65 17 80 3 96 15V24H0Z" />
  <path fill="#ffe5c4" d="M65 17L80 3 88 9 81 7 80 10 77 8Z" />
  <path fill="#3e374f" d="M0 2L43 7 53 4 72 20 96 9V24H0Z" />
  <path fill="#211d2b" d="M12 24L39 11 66 24 96 13V24Z" />
</g>
const scenes = new Map([
  ['SPELL', <g>
    <rect width="96" height="24" fill="#27204d" />
    <path fill="#493681" d="M0 24Q54 23 96 0V24Z" />
    <path fill="#7057b3" d="M11 24Q50 21 76 8L96 3Q73 17 53 24Z" />
    <circle cx="66" cy="11" r="10" fill="#4964bc" stroke="#8eaff5" />
    <ellipse cx="66" cy="11" rx="24" ry="5" transform="rotate(-20 66 11)" fill="none" stroke="#a3dcfb" />
    <path fill="#c1f5ff" d="M66 2L68 9 77 11 68 13 66 21 64 13 55 11 64 9ZM43 4h2v2h-2zM85 16h2v2h-2z" />
  </g>],
  ['MINION', <g>
    <rect width="96" height="24" fill="#437483" />
    <path fill="#d8956e" d="M0 13Q51 2 96 9V24H0Z" />
    <circle cx="65" cy="10" r="6" fill="#ffda94" />
    <path fill="#386067" d="M0 8L23 13 40 4 57 15 67 11 74 14 88 5 96 10V24H0Z" />
    <path fill="#20464b" d="M0 9Q34 8 59 19L96 11V24H0Z" />
    <path fill="#0f292f" d="M24 24L49 19 43 19 48 13 45 13 51 5 57 13 54 13 59 19H53L68 23
      79 18H73L79 11H76L83 1 90 11H87L93 18H87L96 21V24Z" />
  </g>],
  ['WEAPON', <g>
    <rect width="96" height="24" fill="#481e29" />
    <path fill="#94383a" d="M6 24L86 0H96V6L34 24Z" />
    <path fill="#d66031" d="M27 24L87 2 61 16 96 9 52 24Z" />
    <path stroke="#532530" strokeWidth="4" d="M36 24L55 16" />
    <path fill="#ffda9c" d="M52 14L77 3 88 2 80 9 55 20Z" />
    <path fill="#b9534a" d="M54 17L88 2 80 9 55 20Z" />
    <path fill="#ffb453" d="M45 8L54 13 58 24H54L51 16ZM71 18h3v2h-3zM42 5h2v2h-2z" />
  </g>],
  ['LOCATION', <g>
    <rect width="96" height="24" fill="#3c537d" />
    <circle cx="74" cy="11" r="10" fill="#96bcda" />
    <path fill="#56688b" d="M0 12L30 14 50 7 67 17 96 5V24H0Z" />
    <path fill="#18283f" d="M0 24L51 16V9H49L55 3 61 9H59V13H63V6H61L67 0 73 6H71V13H75V9L81 15
      H79V18L96 22V24Z" />
    <path fill="#f9ce8a" d="M54 11h2v3h-2zM66 7h2v4h-2zM64 22v-4a3 3 0 0 1 6 0v4z" />
  </g>],
  ['HERO', <g>
    <rect width="96" height="24" fill="#482839" />
    <path fill="#773542" d="M24 24L53 0H88L96 24Z" />
    <path fill="#a95937" d="M41 24L65 0 93 24Z" />
    <path fill="#ffda8c" d="M49 5L60 11 66 1 72 11 83 5 78 19H54Z" />
    <path fill="#c17a37" d="M49 5L61 16 66 1 71 16 83 5 78 19H54Z" />
    <path fill="#743149" stroke="#fff1c5" d="M66 8L70 13 66 18 62 13Z" />
    <path stroke="#ffda8c" strokeWidth="2" d="M54 21H78" />
  </g>],
  ['HERO_POWER', <g>
    <rect width="96" height="24" fill="#193551" />
    <path fill="#2c5e89" d="M0 18L46 13 35 5 63 10 80 0 76 8 96 5 73 17 93 24H46L52 18Z" />
    <path fill="#41a4ca" d="M36 24L58 14 49 13 65 0H87L70 9 82 8 58 24Z" />
    <path fill="#d7fbff" d="M67 0H78L64 11 76 10 50 24 61 14 51 15Z" />
  </g>],
])

export function TypeLandscape({ kind, card }: { kind: string; card: string }) {
  // Stable across sorting, drawing and changing sides. Do not emit the ID.
  let variant = 0
  for (const ch of card) variant = (variant * 3 + ch.charCodeAt(0)) % 4
  const alternate = variant % 2 && (kind === 'SPELL' ? comet : kind === 'MINION' ? pass : null)
  const scene = alternate || scenes.get(kind)
  if (!scene) return null
  return <svg className="type-landscape" aria-hidden="true" focusable="false"
    data-tint={variant >= 2 && (kind === 'SPELL' || kind === 'MINION') || undefined}
    viewBox="0 0 96 24" preserveAspectRatio="none">{scene}</svg>
}
