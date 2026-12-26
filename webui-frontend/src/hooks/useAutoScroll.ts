import { useCallback, useEffect, useRef, useState } from 'react'

/**
 * Smart stick-to-bottom scroll hook for live log streams and chat timelines.
 * - Scrolls to bottom automatically on initial load and whenever `resetKey` changes.
 * - Follows new items when the user is already near the bottom (within `thresholdPx`).
 * - Pauses auto-follow when the user scrolls upward and counts newly arrived items.
 */
export function useAutoScroll<T extends HTMLElement>({
  itemCount,
  lastItemKey,
  resetKey = '',
  enabled = true,
  thresholdPx = 48,
}: {
  itemCount: number
  lastItemKey: string | number
  resetKey?: string
  enabled?: boolean
  thresholdPx?: number
}) {
  const containerRef = useRef<T | null>(null)
  const stuckRef = useRef(true)
  const prevCountRef = useRef(0)
  const prevResetRef = useRef(resetKey)
  const prevLastKeyRef = useRef<string | number>(lastItemKey)
  const [isAtBottom, setIsAtBottom] = useState(true)
  const [unseenCount, setUnseenCount] = useState(0)

  const scrollToBottom = useCallback((behavior: ScrollBehavior = 'auto') => {
    const el = containerRef.current
    if (!el) return
    el.scrollTo({ top: el.scrollHeight, behavior })
    stuckRef.current = true
    setIsAtBottom(true)
    setUnseenCount(0)
  }, [])

  const onScroll = useCallback(() => {
    const el = containerRef.current
    if (!el) return
    const distance = el.scrollHeight - el.scrollTop - el.clientHeight
    const nearBottom = distance <= thresholdPx
    stuckRef.current = nearBottom
    setIsAtBottom(nearBottom)
    if (nearBottom) {
      setUnseenCount(0)
    }
  }, [thresholdPx])

  useEffect(() => {
    const resetChanged = prevResetRef.current !== resetKey
    const lastChanged = prevLastKeyRef.current !== lastItemKey
    const delta = itemCount - prevCountRef.current

    if (resetChanged) {
      prevResetRef.current = resetKey
      prevCountRef.current = itemCount
      prevLastKeyRef.current = lastItemKey
      stuckRef.current = true
      setIsAtBottom(true)
      setUnseenCount(0)
      requestAnimationFrame(() => scrollToBottom('auto'))
      return
    }

    if (prevCountRef.current === 0 && itemCount > 0) {
      prevCountRef.current = itemCount
      prevLastKeyRef.current = lastItemKey
      if (enabled) {
        requestAnimationFrame(() => scrollToBottom('auto'))
      }
      return
    }

    if (lastChanged) {
      if (enabled && stuckRef.current) {
        requestAnimationFrame(() => scrollToBottom('auto'))
      } else {
        setUnseenCount((n) => n + Math.max(1, delta))
      }
    }

    prevCountRef.current = itemCount
    prevLastKeyRef.current = lastItemKey
  }, [itemCount, lastItemKey, resetKey, enabled, scrollToBottom])

  return {
    containerRef,
    isAtBottom,
    unseenCount,
    onScroll,
    scrollToBottom,
  }
}
