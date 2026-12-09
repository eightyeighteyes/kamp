// Turns a daemon exit into a user-facing error (KAMP-788).
//
// When mpv cannot start, the daemon prints one `KAMP_FATAL mpv_start: <detail>`
// line on stderr and exits with EXIT_MPV_START. Before this, the error escaped
// as a PyInstaller traceback dialog and Electron never learned why the daemon
// was gone. Kept free of Electron imports so `node --test` can exercise it.

// Mirrors EXIT_MPV_START in kamp_daemon/__main__.py.
export const EXIT_MPV_START = 78

// Only the end of stderr matters: the marker is the daemon's last word.
export const STDERR_TAIL_CHARS = 8192

const MARKER = 'KAMP_FATAL mpv_start:'
const DETAIL_MAX_CHARS = 1000

export interface DaemonFatal {
  title: string
  message: string
}

// Keep a bounded tail of the daemon's stderr. Chunks arrive at arbitrary
// boundaries, so the marker is parsed from the joined tail at 'close', never
// from a single chunk.
export function appendStderrTail(tail: string, chunk: string): string {
  const joined = tail + chunk
  return joined.length > STDERR_TAIL_CHARS ? joined.slice(-STDERR_TAIL_CHARS) : joined
}

// The exit code is the signal; the marker is only detail, so a lost marker
// still yields the dialog. Any other exit (taskkill's 1, a clean stop, a
// signal) is not ours to report.
export function describeDaemonExit(
  code: number | null,
  stderrTail: string,
  logPath: string
): DaemonFatal | null {
  if (code !== EXIT_MPV_START) return null

  const markers = stderrTail
    .split(/\r?\n/)
    .filter((line) => line.startsWith(MARKER))
    .map((line) => line.slice(MARKER.length).trim())
    .filter((detail) => detail.length > 0)
  let detail = markers.at(-1) ?? 'No further detail was reported.'
  if (detail.length > DETAIL_MAX_CHARS) detail = `${detail.slice(0, DETAIL_MAX_CHARS)}…`

  return {
    title: "Kamp couldn't start its audio engine",
    message:
      "Kamp's audio player (mpv) failed to start, so Kamp has to close.\n\n" +
      `${detail}\n\n` +
      `More detail is in the log at:\n${logPath}`
  }
}
