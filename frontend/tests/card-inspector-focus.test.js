import React, { cloneElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, expect, it, vi } from 'vitest'
import { useCardInspector } from '../src/CardInspector'

// Run the real popup effects with a controlled frame boundary and no DOM dependency.
const effects = vi.hoisted(() => [])
vi.mock('react', async original => ({
  ...await original(),
  useEffect: effect => effects.push(effect),
}))

const cleanups = []
afterEach(() => {
  for (const dispose of cleanups.splice(0)) dispose?.()
  effects.length = 0
  vi.unstubAllGlobals()
})

function focusCard(keyboard = true, pinned = false) {
  const host = Object.assign(new EventTarget(), { setTimeout, clearTimeout })
  const dismiss = vi.fn()
  let nextFrame
  vi.stubGlobal('window', host)
  vi.stubGlobal('requestAnimationFrame', callback => { nextFrame = callback; return 1 })
  vi.stubGlobal('cancelAnimationFrame', () => { nextFrame = undefined })
  const anchor = { isConnected: true, matches: selector => keyboard && selector === ':focus-visible' }
  function Fixture() {
    const { label, popup } = useCardInspector('match')
    if (popup) return cloneElement(popup, { dismiss })
    const button = label('A', '试验随从')
    if (pinned) button.props.onClick({ type: 'click', currentTarget: anchor })
    else if (keyboard) button.props.onFocus({ type: 'focus', currentTarget: anchor })
    else button.props.onMouseEnter({ type: 'mouseenter', currentTarget: anchor })
    return null
  }
  renderToStaticMarkup(React.createElement(Fixture))
  for (const effect of effects) cleanups.push(effect())
  return { dismiss, frame: () => nextFrame?.(), fire: name => host.dispatchEvent(new Event(name)) }
}

it.each(['resize', 'scroll'])('keeps the new card through pending %s but dismisses on later movement', name => {
  const { dismiss, frame, fire } = focusCard()
  fire(name)
  expect(dismiss).not.toHaveBeenCalled()
  frame()
  fire(name)
  expect(dismiss).toHaveBeenCalledOnce()
})

it('still handles loss of focus before the first frame', () => {
  const { dismiss, fire } = focusCard()
  fire('blur')
  expect(dismiss).toHaveBeenCalledOnce()
})

it('does not retain a pointer preview across a resize', () => {
  const { dismiss, fire } = focusCard(false)
  fire('resize')
  expect(dismiss).toHaveBeenCalledOnce()
})

it.each([true, false])('keeps an expanded card through resize (keyboard focus %s)', keyboard => {
  const { dismiss, fire, frame } = focusCard(keyboard, true)
  fire('resize')
  frame()
  fire('resize')
  expect(dismiss).not.toHaveBeenCalled()
  fire('scroll')
  expect(dismiss).toHaveBeenCalledOnce()
})

it('does not install layout listeners after unmount', () => {
  const { dismiss, frame, fire } = focusCard()
  for (const dispose of cleanups.splice(0)) dispose?.()
  frame()
  fire('resize')
  fire('scroll')
  expect(dismiss).not.toHaveBeenCalled()
})
