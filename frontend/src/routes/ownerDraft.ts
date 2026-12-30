import { useCallback, useContext, useLayoutEffect, useState } from 'react'
import type { ReviewField } from '../fieldDecision'
import { DraftContext, useDraftIndicator } from '../sessionDraft'
import type { SeriesRow } from '../seriesEntry'

type Editor =
  | { mode: 'entry' | 'names'; value: string; initial: string }
  | { mode: 'subset'; value: readonly string[]; initial: readonly string[] }
  | { mode: 'series'; value: readonly SeriesRow[]; initial: readonly SeriesRow[] }

interface FieldDraft {
  authority: string
  editor: Editor
}

function changed(editor: Editor) {
  switch (editor.mode) {
    case 'entry':
    case 'names':
      return editor.value !== editor.initial
    case 'subset':
      return (
        editor.value.length !== editor.initial.length ||
        editor.value.some((genre) => !editor.initial.includes(genre))
      )
    case 'series':
      return (
        editor.value.length !== editor.initial.length ||
        editor.value.some(
          ({ name, number }, index) =>
            name !== editor.initial[index]?.name || number !== editor.initial[index].number,
        )
      )
  }
}

// Keep the text exactly as typed, including a deliberate empty value. A
// refreshed offer, decision or target must never inherit an earlier edit.
export function useOwnerDraft(ownerKey: string, field: ReviewField) {
  const key = `field:${ownerKey}` as const
  const store = useContext(DraftContext)
  const authority = JSON.stringify([
    field.targetFingerprint,
    field.proposalId,
    field.offerDigest,
    field.humanDecision?.decision_id,
  ])
  const [draft, setDraft] = useState<FieldDraft | null>(
    () => (store?.values.get(key) as FieldDraft | undefined) ?? null,
  )
  const editor =
    draft?.authority === authority &&
    field.ownerControl?.withdraw !== 'in_progress' &&
    field.ownerControl?.[draft.editor.mode]
      ? draft.editor
      : null
  const dirty = draft?.authority === authority && changed(draft.editor)
  useDraftIndicator(key, dirty)
  useLayoutEffect(() => {
    if (dirty) store?.values.set(key, draft)
    else store?.values.delete(key)
  }, [store, key, dirty, draft])
  const edit = useCallback(
    (next: Editor | null) => setDraft(next ? { authority, editor: next } : null),
    [authority],
  )
  return { editor, dirty, edit }
}
