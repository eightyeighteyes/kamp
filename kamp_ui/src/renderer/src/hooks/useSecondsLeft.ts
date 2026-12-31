import { useEffect, useState } from 'react'
import { retrySecondsLeft } from '../../../shared/wishlistView'

// Seconds until a rate-limited service may be asked again. Ticks once a second
// while a countdown is showing, and not otherwise.
export function useSecondsLeft(retryAfter: number, receivedAt: number): number {
  const [now, setNow] = useState(() => Date.now() / 1000)
  const left = retrySecondsLeft(retryAfter, receivedAt, Math.max(now, receivedAt))
  useEffect(() => {
    if (left <= 0) return
    const id = setInterval(() => setNow(Date.now() / 1000), 1000)
    return () => clearInterval(id)
  }, [left])
  return left
}
