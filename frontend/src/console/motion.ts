import { useEffect, useLayoutEffect, useRef } from 'react'

export function useMotionInput() {
  useEffect(() => {
    const root = document.documentElement
    const pointer = () => { root.dataset.input = 'pointer' }
    const keyboard = (event: KeyboardEvent) => {
      if (!event.metaKey && !event.ctrlKey && !event.altKey) root.dataset.input = 'keyboard'
    }
    document.addEventListener('pointerdown', pointer, true)
    document.addEventListener('keydown', keyboard, true)
    return () => {
      document.removeEventListener('pointerdown', pointer, true)
      document.removeEventListener('keydown', keyboard, true)
      delete root.dataset.input
    }
  }, [])
}

export function useSelectionMarker<T extends HTMLElement>(value: string) {
  const track = useRef<T>(null)
  const marker = useRef<HTMLSpanElement>(null)

  function placeMarker(container: HTMLElement, indicator: HTMLSpanElement) {
    const active = container.querySelector<HTMLElement>('[aria-current="page"], [aria-selected="true"]')
    indicator.style.opacity = active ? '1' : '0'
    if (!active) return
    const bounds = container.getBoundingClientRect()
    const item = active.getBoundingClientRect()
    const left = Math.max(0, item.left - bounds.left)
    const right = Math.max(0, bounds.right - item.right)
    indicator.style.clipPath = `inset(0 ${right}px 0 ${left}px round var(--marker-radius, 0px))`
  }

  useLayoutEffect(() => {
    const container = track.current
    const indicator = marker.current
    if (container && indicator) placeMarker(container, indicator)
  }, [value])

  useEffect(() => {
    const container = track.current
    const indicator = marker.current
    if (!container || !indicator) return
    const observer = new ResizeObserver(() => placeMarker(container, indicator))
    observer.observe(container)
    for (const item of container.children) {
      if (item !== indicator) observer.observe(item)
    }
    return () => observer.disconnect()
  }, [])

  return { track, marker }
}

// Radix leaves a closing surface mounted through its exit animation.
export function useLastPresent<T>(value: T | undefined) {
  const last = useRef<T | undefined>(undefined)
  useLayoutEffect(() => { if (value !== undefined) last.current = value }, [value])
  return value ?? last.current
}
