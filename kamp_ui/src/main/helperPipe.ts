// Error guards for the now-playing helper's process and pipes (KAMP-786).
//
// Node throws an 'error' event that has no listener, and Electron shows that
// throw as a modal "A JavaScript error occurred" dialog. A helper that dies
// (killed, refused by the OS, or self-exiting via its heartbeat watchdog) leaves
// stdin.writable true until a write actually fails, so the next 30s ping lands
// in a closed pipe and fails asynchronously in WriteWrap.onWriteComplete: EOF on
// Windows, EPIPE on POSIX. No writability check can close that race, so the
// errors have to be absorbed where they surface.
//
// Kept free of Electron imports (type-only imports) so `node --test` loads it.
import type { EventEmitter } from 'node:events'

export interface HelperProcess extends EventEmitter {
  stdin: EventEmitter | null
  stdout: EventEmitter | null
  stderr: EventEmitter | null
}

function describe(err: unknown): string {
  if (err instanceof Error) {
    const code = (err as NodeJS.ErrnoException).code
    return code ? `${err.message} (${code})` : err.message
  }
  return String(err)
}

// Attach 'error' listeners to the helper and all three pipes, and call onDead
// once, on the first sign the helper is gone: its exit, a spawn failure, or a
// failed pipe. Spawn failures emit 'error' and never 'exit', so 'exit' alone
// would leave the heartbeat writing into nothing.
export function guardHelperProcess(child: HelperProcess, onDead: (reason: string) => void): void {
  let dead = false
  const report = (reason: string): void => {
    if (dead) return
    dead = true
    onDead(reason)
  }

  child.on('exit', (code: number | null, signal: string | null) => {
    report(signal ? `exited (signal ${signal})` : `exited (code ${code})`)
  })
  child.on('error', (err: unknown) => report(`process error: ${describe(err)}`))
  for (const [name, stream] of [
    ['stdin', child.stdin],
    ['stdout', child.stdout],
    ['stderr', child.stderr]
  ] as const) {
    stream?.on('error', (err: unknown) => report(`${name} error: ${describe(err)}`))
  }
}
