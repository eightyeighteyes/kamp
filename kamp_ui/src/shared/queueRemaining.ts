// KAMP-792: how much play time is left in the queue.
//
// Pure and allocation-free: the queue panel evaluates it from a store selector
// on every playback tick (~4 Hz), over a queue that can hold thousands of tracks.

export type QueueTrackTiming = { readonly id: number; readonly duration: number }

// What the player reports right now. It is updated separately from the queue
// (the queue refreshes asynchronously after each player event), so it can
// briefly describe a different track than queue[position].
export type LivePlayback = {
  readonly trackId: number | null
  readonly position: number
  readonly duration: number
}

export type QueueRemaining = {
  // Sum of known durations still to play.
  seconds: number
  // Tracks still to play whose duration is unknown (<= 0), excluded from seconds.
  unknown: number
}

export function queueRemaining(
  tracks: readonly QueueTrackTiming[],
  position: number,
  live: LivePlayback
): QueueRemaining {
  let seconds = 0
  let unknown = 0
  // position -1 means the queue is empty. Once the queue has played to its end
  // the daemon reports tracks.length (KAMP-794), so the loop sums nothing.
  const start = position < 0 ? 0 : position
  for (let i = start; i < tracks.length; i++) {
    const track = tracks[i]
    if (track.duration <= 0) {
      unknown++
      continue
    }
    if (i === position && live.trackId === track.id) {
      // Only trust the player's elapsed time while it is on the queue's
      // current track; mid-advance it belongs to the next track, and mixing
      // the two makes the total dip by a track's length and snap back.
      const length = live.duration > 0 ? live.duration : track.duration
      seconds += Math.max(0, length - live.position)
    } else {
      seconds += track.duration
    }
  }
  return { seconds, unknown }
}

// The line under the queue header, or null to hide it. `fmt` is injected so
// this module stays free of renderer imports (it runs under node --test).
export function formatQueueRemaining(
  remaining: QueueRemaining,
  fmt: (seconds: number) => string
): string | null {
  // Under a second would format as "0s", which reads as "done". An all-unknown
  // remainder has no number to show, and "—+" says nothing useful.
  if (remaining.seconds < 1) return null
  return `${fmt(remaining.seconds)}${remaining.unknown > 0 ? '+' : ''} remaining`
}
