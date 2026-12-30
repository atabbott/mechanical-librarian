import { useLayoutEffect, useRef, useState } from 'react'
import type { SettingsView } from '../api/http'
import { FieldInput } from '../components/FieldRow'
import { controlId, descriptionId, errorId } from '../fieldControls'
import type { SecretWrite } from '../settingsDraft'

export const SettingsSecret = ({
  fieldId,
  label,
  saving,
  error,
  view,
  pending,
  onChange,
}: {
  fieldId: string
  label: string
  saving: boolean
  error?: string | undefined
  view: SettingsView
  pending: SecretWrite | undefined
  onChange: (value: SecretWrite | undefined) => void
}) => {
  const presence = view.secrets.find((item) => item.field_id === fieldId)
  // A pending replacement reopens its editor when the row remounts, so a review
  // link back to it lands on the value that will be sent.
  const [editing, setEditing] = useState(!presence?.configured || pending?.operation === 'replace')
  const [confirmingClear, setConfirmingClear] = useState(false)
  const nextFocus = useRef<'input' | 'replace' | 'clear' | 'confirm' | 'keep' | null>(null)
  const replace = useRef<HTMLButtonElement>(null)
  const clear = useRef<HTMLButtonElement>(null)
  const confirm = useRef<HTMLButtonElement>(null)
  const keep = useRef<HTMLButtonElement>(null)
  useLayoutEffect(() => {
    const target = nextFocus.current
    nextFocus.current = null
    if (target === 'input') document.getElementById(controlId(fieldId))?.focus()
    else if (target) ({ replace, clear, confirm, keep })[target].current?.focus()
  })
  if (pending?.operation === 'clear')
    return (
      <div className="settings-secret-state">
        <strong>Will be cleared when you save</strong>
        <button
          type="button"
          ref={keep}
          disabled={saving}
          id={controlId(fieldId)}
          aria-invalid={error ? true : undefined}
          aria-describedby={`${descriptionId(fieldId)}${error ? ` ${errorId(fieldId)}` : ''}`}
          onClick={() => {
            nextFocus.current = 'clear'
            onChange(undefined)
          }}
        >
          Keep configured {label}
        </button>
      </div>
    )
  if (!editing && presence?.configured)
    return (
      <div className="settings-secret-state">
        <strong>{presence.indicator ?? 'Configured'}</strong>
        {confirmingClear ? (
          <div role="alert" className="settings-clear-confirmation">
            <span>The key is cleared when you save.</span>
            <button
              type="button"
              ref={confirm}
              disabled={saving}
              onClick={() => {
                nextFocus.current = 'keep'
                onChange({ field_id: fieldId, operation: 'clear' })
                setConfirmingClear(false)
              }}
            >
              Confirm clear {label}
            </button>
            <button
              type="button"
              disabled={saving}
              onClick={() => {
                nextFocus.current = 'clear'
                setConfirmingClear(false)
              }}
            >
              Keep {label}
            </button>
          </div>
        ) : (
          <span>
            <button
              type="button"
              ref={replace}
              disabled={saving}
              onClick={() => {
                nextFocus.current = 'input'
                setEditing(true)
              }}
            >
              Replace {label}
            </button>
            <button
              type="button"
              ref={clear}
              disabled={saving}
              onClick={() => {
                nextFocus.current = 'confirm'
                setConfirmingClear(true)
              }}
            >
              Clear {label}
            </button>
          </span>
        )}
      </div>
    )
  return (
    <div className="settings-secret-editor">
      <FieldInput
        fieldId={fieldId}
        error={error}
        type="password"
        disabled={saving}
        autoComplete="new-password"
        maxLength={2048}
        aria-label={presence?.configured ? `Replacement ${label}` : `New ${label}`}
        value={pending?.value ?? ''}
        onChange={(event) =>
          onChange({
            field_id: fieldId,
            operation: presence?.configured ? 'replace' : 'set',
            value: event.currentTarget.value,
          })
        }
      />
      <small>Sent once when you save and never shown again.</small>
      {presence?.configured ? (
        <button
          type="button"
          disabled={saving}
          onClick={() => {
            nextFocus.current = 'replace'
            onChange(undefined)
            setEditing(false)
          }}
        >
          Cancel replacement {label}
        </button>
      ) : null}
    </div>
  )
}
