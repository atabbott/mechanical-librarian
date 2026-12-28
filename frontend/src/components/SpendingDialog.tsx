// The dialog at a cover or description model change whose estimate does not
// fit what is left this month (ADR-0120 decision 16). Escape is Cancel; the
// dialog keeps Tab inside, and the
// hook in spendingAsk.tsx returns focus to the control that opened it.
import { useEffect, useRef } from 'react'
import { createPortal } from 'react-dom'

import type { SpendingAnswer } from '../api/http'
import { askUntilTheLimit, cancelLabel, changeWithoutLabel, dialogTitle } from '../reviewerSpending'

export function SpendingDialog({
  body,
  onAnswer,
}: {
  body: string
  onAnswer: (answer: SpendingAnswer | null) => void
}) {
  const dialog = useRef<HTMLDialogElement>(null)
  useEffect(() => {
    const element = dialog.current
    if (!element || element.open) return
    element.showModal()
    return () => {
      element.close()
    }
  }, [])
  return createPortal(
    <dialog
      ref={dialog}
      className="spending-dialog"
      aria-labelledby="spending-dialog-title"
      aria-describedby="spending-dialog-body"
      onKeyDown={(event) => {
        // Tab and Shift+Tab wrap among the three buttons, never to the
        // browser's own controls.
        if (event.key !== 'Tab') return
        const buttons = [...event.currentTarget.querySelectorAll('button')]
        const edge = event.shiftKey ? buttons[0] : buttons.at(-1)
        if (document.activeElement !== edge) return
        event.preventDefault()
        ;(event.shiftKey ? buttons.at(-1) : buttons[0])?.focus()
      }}
      onCancel={(event) => {
        // Escape is Cancel.
        event.preventDefault()
        onAnswer(null)
      }}
    >
      <h2 id="spending-dialog-title">{dialogTitle}</h2>
      <p id="spending-dialog-body">{body}</p>
      <div className="spending-dialog-actions">
        <button type="button" autoFocus onClick={() => onAnswer('ask')}>
          {askUntilTheLimit}
        </button>
        <button type="button" onClick={() => onAnswer('without')}>
          {changeWithoutLabel}
        </button>
        <button type="button" onClick={() => onAnswer(null)}>
          {cancelLabel}
        </button>
      </div>
    </dialog>,
    document.body,
  )
}
