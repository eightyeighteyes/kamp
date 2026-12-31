import { useEffect, useRef } from 'react'
import { trapFocus } from '../../../shared/mbDialogState'

const FOCUSABLE = 'button:not([disabled]), [href], input, select, textarea, [tabindex="0"]'

/**
 * The keys of a dialog that holds the focus. One document listener for the
 * dialog's life, reading the latest render through a ref. It stops EVERY key:
 * App's window shortcuts would otherwise skip tracks on the arrows and toggle
 * playback on Space, and App blocking Space's default would stop a focused
 * button activating. The focus-modality tracker is a window capture listener,
 * so it has already seen the key (KAMP-791 key order).
 *
 * Tab stays inside the dialog; every other key goes to *onKey*, which calls
 * preventDefault only for the keys it acts on.
 */
export function useDialogKeys(
  dialogRef: React.RefObject<HTMLElement | null>,
  onKey: (e: KeyboardEvent, dialog: HTMLElement) => void
): void {
  const onKeyRef = useRef<(e: KeyboardEvent) => void>(() => {})
  useEffect(() => {
    onKeyRef.current = (e: KeyboardEvent): void => {
      e.stopPropagation() // KAMP-844: no key reaches App while the dialog is open
      const dialog = dialogRef.current
      if (!dialog) return
      if (e.key !== 'Tab') {
        onKey(e, dialog)
        return
      }
      const focusables = [...dialog.querySelectorAll<HTMLElement>(FOCUSABLE)]
      const at = focusables.indexOf(document.activeElement as HTMLElement)
      const to = trapFocus(at, focusables.length, e.shiftKey)
      if (to !== null) {
        e.preventDefault()
        focusables[to].focus()
      }
    }
  })
  useEffect(() => {
    const handler = (e: KeyboardEvent): void => onKeyRef.current(e)
    document.addEventListener('keydown', handler)
    return () => document.removeEventListener('keydown', handler)
  }, [])
}
