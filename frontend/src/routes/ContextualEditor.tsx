// A single unchanged field, without moving the ribbon or its selection (#1527).
import { useContext, useEffect, useId, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import { createPortal } from 'react-dom'

import type { DecisionCommand } from '../api/http'
import { contextualEditable, sameSelectedValue } from '../fieldDecision'
import { displayValue } from '../api/http'
import type { ChoiceProgress, ReviewField } from '../fieldDecision'
import { destinationLabel } from '../labels'
import { DraftContext, useDraftIndicator, useSessionDraft } from '../sessionDraft'

const binding = (field: ReviewField, caseId: string) =>
  JSON.stringify([
    caseId,
    field.targetFingerprint,
    field.proposalId,
    field.offerDigest,
    field.humanDecision?.decision_id,
    field.ownerControl?.current,
  ])

interface Draft {
  original: string
  value: string
  authority: string
}

export function ContextualEditor({
  ownerKey,
  caseId,
  workTitle,
  returnFocus,
  originalField,
  currentField,
  blocked,
  progress,
  status,
  failed,
  retry,
  submit,
  close,
}: {
  ownerKey: string
  caseId: string
  workTitle: string
  returnFocus: HTMLElement | null
  originalField: ReviewField
  currentField: ReviewField | undefined
  blocked: boolean
  progress: ChoiceProgress
  status: string
  failed: boolean
  retry: (() => unknown) | undefined
  submit: (
    field: ReviewField,
    outcome: 'owner_entered',
    value: DecisionCommand['selectedValue'],
  ) => unknown
  close: () => void
}) {
  const key = `contextual:${ownerKey}:${originalField.destination}` as const
  const currentText = (field: ReviewField) =>
    typeof field.ownerControl?.current === 'string' ? field.ownerControl.current : ''
  const initial = (): Draft => ({
    original: currentText(originalField),
    value: currentText(originalField),
    authority: binding(originalField, caseId),
  })
  const store = useContext(DraftContext)
  const [saved, setSaved] = useSessionDraft<Draft | null>(key, null)
  const draft = saved ?? initial()
  const edited = saved !== null && draft.value !== draft.original
  useDraftIndicator(key, edited)
  const [problem, setProblem] = useState('')
  const [confirmClear, setConfirmClear] = useState(false)
  const sent = useRef(false)
  const id = useId()
  const label = destinationLabel(originalField.destination)
  const eligible = currentField !== undefined && contextualEditable(currentField)
  const changed = currentField === undefined || draft.authority !== binding(currentField, caseId)
  const recording = progress?.phase === 'recording'
  const busy = blocked || recording
  useEffect(() => {
    // A released attempt may be silent (for example, an offer check). The
    // controller's progress, not its alert wording, owns the submission lock.
    if ((progress === null || progress.phase === 'failed') && !blocked) sent.current = false
  }, [progress, blocked])
  useEffect(() => {
    if (!sent.current || progress?.phase !== 'confirmed') return
    sent.current = false
    setSaved(null)
    store?.values.delete(key)
    store?.mark(key, false)
    close()
  }, [progress, setSaved, close, store, key])
  const value = draft.value.normalize('NFC').replace(/\s+/gu, ' ').trim()
  const clearing = !value && currentField?.ownerControl?.clear === true
  // Only the choice on screen is sent again: another one replaces the failed
  // command, so an earlier value is never recorded in its place.
  const choice: DecisionCommand['selectedValue'] =
    confirmClear || !value ? { kind: 'empty', value: null } : { kind: 'text', value }
  const retryPending =
    progress?.phase === 'failed' &&
    progress.command.outcome === 'owner_entered' &&
    sameSelectedValue(progress.command.selectedValue, choice)
  const told = progress?.phase === 'failed' && !retryPending ? '' : status
  const update = (value: string) => {
    setProblem('')
    // A reviewed change is the draft's base from then on, even when unedited.
    setSaved(
      value === draft.original && draft.authority === initial().authority
        ? null
        : { ...draft, value },
    )
  }
  const sendClear = () => {
    if (
      busy ||
      changed ||
      !eligible ||
      !currentField.ownerControl?.clear ||
      sent.current ||
      retryPending
    )
      return
    sent.current = true
    submit(currentField, 'owner_entered', { kind: 'empty', value: null })
  }
  return (
    <ContextualDialog
      returnFocus={returnFocus}
      busy={recording}
      close={close}
      labelledBy={`${id}-title`}
    >
      <header className="contextual-editor-heading">
        <h2 id={`${id}-title`}>
          {confirmClear ? `Clear ${label.toLowerCase()}?` : `Edit ${label}`}
        </h2>
        <button type="button" className="contextual-close" disabled={recording} onClick={close}>
          Close
        </button>
      </header>
      {workTitle ? (
        <p className="contextual-work">
          <bdi>{workTitle}</bdi>
        </p>
      ) : null}
      <p>
        Current value:{' '}
        <bdi>
          {displayValue(
            currentField?.ownerControl?.current ??
              currentField?.currentRaw ??
              originalField.currentRaw,
          )}
        </bdi>
      </p>
      {changed ? (
        <>
          <p role="status">
            This field changed while you were editing. Review the current value before recording
            your draft.
          </p>
          <p>
            Original value: <bdi>{draft.original}</bdi>
          </p>
        </>
      ) : null}
      {!eligible ? (
        <p role="status">This field cannot be edited here now. Your draft is kept in this tab.</p>
      ) : null}
      {retryPending && retry ? (
        <button
          type="button"
          disabled={busy}
          onClick={() => {
            sent.current = true
            retry()
          }}
        >
          Try the same choice again
        </button>
      ) : null}
      {confirmClear ? (
        <>
          <p>
            {label} will be left empty when this choice is written. Automatic won’t fill it while
            your answer stands.
          </p>
          <p role="alert">{failed ? told : ''}</p>
          <div className="spending-dialog-actions contextual-actions">
            <button type="button" autoFocus disabled={busy} onClick={() => setConfirmClear(false)}>
              Keep editing
            </button>
            <button
              type="button"
              className="contextual-primary"
              disabled={busy || retryPending || changed || !eligible}
              onClick={sendClear}
            >
              Clear {label.toLowerCase()}
            </button>
          </div>
        </>
      ) : (
        <form
          className="owner-entry"
          noValidate
          onSubmit={(event) => {
            event.preventDefault()
            if (busy || changed || !eligible || sent.current || retryPending) return
            if (!value && !clearing) {
              setProblem('Enter a value first.')
              return
            }
            if (
              Array.from(value).length > (currentField.ownerControl?.entry?.maxCharacters ?? 512)
            ) {
              setProblem(
                `Use up to ${String(currentField.ownerControl?.entry?.maxCharacters)} characters.`,
              )
              return
            }
            if (value === currentField.ownerControl?.current) {
              setProblem('That is already the current value.')
              return
            }
            setProblem('')
            if (clearing) {
              setConfirmClear(true)
              return
            }
            sent.current = true
            submit(currentField, 'owner_entered', { kind: 'text', value })
          }}
        >
          <label htmlFor={`${id}-value`}>Your value for {label}</label>
          <input
            id={`${id}-value`}
            autoFocus
            type="text"
            dir="auto"
            autoComplete="off"
            disabled={busy}
            value={draft.value}
            aria-describedby={`${id}-problem`}
            onChange={(event) => update(event.target.value)}
          />
          {edited ? (
            <p className="owner-draft">Draft · Kept in this tab while you browse.</p>
          ) : null}
          {currentField?.ownerControl?.entry?.suggestions
            .filter((suggestion) => suggestion.rule === 'previous')
            .map((suggestion) => (
              <button
                type="button"
                key={suggestion.rule}
                disabled={busy}
                onClick={() => update(suggestion.value)}
              >
                Use previous value <bdi>{suggestion.value}</bdi>
              </button>
            ))}
          <p id={`${id}-problem`} role="alert">
            {problem || (failed ? told : '')}
          </p>
          {!failed ? <p role="status">{told}</p> : null}

          <div className="spending-dialog-actions contextual-actions">
            {changed ? (
              <button
                type="button"
                disabled={busy || !eligible}
                className="contextual-review"
                onClick={(event) => {
                  if (!currentField) return
                  setSaved({
                    ...draft,
                    original: currentText(currentField),
                    authority: binding(currentField, caseId),
                  })
                  // This button goes with the notice; the draft takes focus.
                  event.currentTarget.form?.querySelector('input')?.focus()
                }}
              >
                I reviewed the current value
              </button>
            ) : null}
            {!clearing && currentField?.ownerControl?.clear ? (
              <button
                type="button"
                disabled={busy || changed || !eligible}
                onClick={() => setConfirmClear(true)}
              >
                Clear {label.toLowerCase()}
              </button>
            ) : null}
            <button
              type="button"
              disabled={recording}
              onClick={() => {
                setSaved(null)
                store?.values.delete(key)
                store?.mark(key, false)
                close()
              }}
            >
              Discard draft
            </button>
            <button
              type="submit"
              className="contextual-primary"
              disabled={busy || retryPending || changed || !eligible}
            >
              {progress?.phase === 'recording'
                ? 'Recording…'
                : clearing
                  ? `Clear ${label.toLowerCase()}`
                  : 'Record this value'}
            </button>
          </div>
        </form>
      )}
    </ContextualDialog>
  )
}

// The modal owns native inertness, keyboard containment and return focus.
function ContextualDialog({
  returnFocus,
  busy,
  close,
  labelledBy,
  children,
}: {
  returnFocus: HTMLElement | null
  busy: boolean
  close: () => void
  labelledBy: string
  children: ReactNode
}) {
  const dialog = useRef<HTMLDialogElement>(null)
  const trigger = useRef(returnFocus)
  useEffect(() => {
    const element = dialog.current
    const opener = trigger.current
    element?.showModal()
    element?.querySelector<HTMLInputElement>('input')?.focus()
    return () => {
      element?.close()
      if (opener?.isConnected) {
        opener.focus({ preventScroll: true })
        return
      }
      // A recorded field leaves the list its Edit was in. The ribbon takes
      // focus and comes into view, with the line that names the answer.
      const tab = document.querySelector<HTMLElement>('.field-filmstrip [aria-current="true"]')
      tab?.focus({ preventScroll: true })
      tab?.scrollIntoView({ block: 'center', inline: 'nearest' })
    }
  }, [])
  return createPortal(
    <dialog
      ref={dialog}
      className="spending-dialog contextual-editor"
      aria-labelledby={labelledBy}
      onCancel={(event) => {
        event.preventDefault()
        if (!busy) close()
      }}
      onKeyDown={(event) => {
        if (event.key !== 'Tab') return
        const controls = [
          ...event.currentTarget.querySelectorAll<HTMLElement>(
            'input:not(:disabled), button:not(:disabled)',
          ),
        ]
        const edge = event.shiftKey ? controls[0] : controls.at(-1)
        if (document.activeElement === edge) {
          event.preventDefault()
          ;(event.shiftKey ? controls.at(-1) : controls[0])?.focus()
        }
      }}
    >
      {children}
    </dialog>,
    document.body,
  )
}
