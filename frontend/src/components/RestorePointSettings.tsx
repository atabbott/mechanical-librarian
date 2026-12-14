import { useQueryClient } from '@tanstack/react-query'
import { useEffect, useRef, useState } from 'react'
import type { Dispatch, SetStateAction } from 'react'

import {
  ApiError,
  BuildMismatchError,
  SessionExpiredError,
  refusalCopy,
  uncertainWriteOutcome,
} from '../api/http'
import type { ReviewHttp, RestorePointView } from '../api/http'
import { descriptionId } from '../fieldControls'
import { invalidateForegroundQueries, queryWorkClass, useRequiredQuery } from '../queryWork'
import { Button } from './Button'
import { FieldRow } from './FieldRow'
import { StaleBuildRead } from './StaleBuildRead'

/** Every word the restore point row shows, in one place (#2164). */
const restorePointCopy = {
  title: 'Restore point',
  description:
    'A copy of the database from before an upgrade. While it is kept, unused cover files are kept too.',
  trigger: 'Delete restore point',
  question: 'Delete the restore point? It cannot be undone.',
  confirmGroup: 'Confirm delete restore point',
  confirm: 'Delete restore point',
  sending: 'Deleting…',
  keep: 'Keep restore point',
  done: 'The restore point was deleted.',
  changed: 'The restore point changed, so nothing was deleted.',
  unsafe:
    '/data/regeneration-backup is not a private folder Mechanical Librarian made, so nothing was deleted. Move it out of /data.',
  failed: 'The restore point was not deleted. Try again.',
  noAnswer: 'No answer came back. Try again.',
  staleLead: 'The restore point was not deleted.',
} as const

/**
 * What Settings' restore point row shows. `refused` is a refusal the server
 * gave before anything was deleted; `unconfirmed` is an outcome the browser
 * cannot know until it reads again; `stale` met a newer server build.
 */
export type RestorePointState =
  | { kind: 'idle' }
  | { kind: 'confirming' }
  | { kind: 'sending' }
  | { kind: 'done' }
  | { kind: 'refused'; text: string }
  | { kind: 'unconfirmed' }
  | { kind: 'stale' }

const restorePointKey = ['restore-point']

const failure = (error: unknown): RestorePointState =>
  error instanceof SessionExpiredError
    ? { kind: 'idle' }
    : error instanceof BuildMismatchError
      ? { kind: 'stale' }
      : uncertainWriteOutcome(error)
        ? { kind: 'unconfirmed' }
        : {
            kind: 'refused',
            text:
              error instanceof ApiError && error.code === 'restore_point_changed'
                ? restorePointCopy.changed
                : error instanceof ApiError && error.code === 'restore_point_unsafe'
                  ? restorePointCopy.unsafe
                  : refusalCopy(error, restorePointCopy.failed),
          }

/**
 * Settings' restore point row, in store and file mode, shown only while
 * `regenerate-derived` keeps one. It deletes it outside Save settings, after
 * one question. The page holds its state, so the outcome stays through a save
 * and a section visit.
 */
export const RestorePointSettings = ({
  http,
  state: [state, setState],
}: {
  http: ReviewHttp
  state: [RestorePointState, Dispatch<SetStateAction<RestorePointState>>]
}) => {
  const client = useQueryClient()
  const query = useRequiredQuery({
    queryKey: restorePointKey,
    queryFn: (queryContext) =>
      http.getRestorePoint(queryContext.signal, queryWorkClass(queryContext)),
    retry: false,
  })
  // One request at a time, whatever the render in hand says.
  const sending = useRef(false)
  // Counts presses, so that a repeated refusal is a new alert and is read out again.
  const [presses, setPresses] = useState(0)
  // Where focus goes once the next render is on the page.
  const focusNext = useRef<'trigger' | 'question' | 'status' | 'reload' | undefined>(undefined)
  const trigger = useRef<HTMLButtonElement>(null)
  const question = useRef<HTMLParagraphElement>(null)
  const status = useRef<HTMLParagraphElement>(null)
  const reload = useRef<HTMLButtonElement>(null)
  useEffect(() => {
    const target = focusNext.current
    if (target === undefined) return
    focusNext.current = undefined
    const refs = { trigger, question, status, reload }
    refs[target].current?.focus()
  })

  const revision = query.data?.revision ?? null
  // An answer that never came back is settled by the read after it: none
  // kept means the delete went through.
  const settled = state.kind === 'unconfirmed' && query.isSuccess && !query.isFetching
  useEffect(() => {
    if (settled && revision === null) setState({ kind: 'done' })
  }, [settled, revision, setState])

  const remove = async (expected: string) => {
    // The page's state survives a remount, when this row's ref starts over.
    if (sending.current || state.kind === 'sending') return
    sending.current = true
    setPresses((value) => value + 1)
    setState({ kind: 'sending' })
    let next: RestorePointState = { kind: 'done' }
    try {
      await http.deleteRestorePoint(expected)
    } catch (error) {
      next = failure(error)
    } finally {
      sending.current = false
    }
    if (next.kind === 'done')
      client.setQueryData<RestorePointView>(restorePointKey, { revision: null })
    setState(next)
    focusNext.current =
      next.kind === 'done'
        ? 'status'
        : next.kind === 'stale'
          ? 'reload'
          : next.kind === 'idle'
            ? undefined
            : 'trigger'
    if (next.kind !== 'stale')
      await invalidateForegroundQueries(client, { queryKey: restorePointKey })
  }

  // Nothing while the read is loading or failed, or while none is kept.
  if (!query.isSuccess || (revision === null && state.kind !== 'done')) return null
  const asking = state.kind === 'confirming' || state.kind === 'sending'
  const pending = state.kind === 'sending'
  return (
    <FieldRow
      fieldId="restore-point"
      group
      title={restorePointCopy.title}
      description={restorePointCopy.description}
    >
      <div className="settings-password">
        {state.kind === 'done' ? (
          <p className="settings-password-status" role="status" tabIndex={-1} ref={status}>
            {restorePointCopy.done}
          </p>
        ) : state.kind === 'refused' || state.kind === 'unconfirmed' ? (
          <p key={presses} className="settings-field-error" role="alert">
            {state.kind === 'refused' ? state.text : restorePointCopy.noAnswer}
          </p>
        ) : state.kind === 'stale' ? (
          <StaleBuildRead lead={restorePointCopy.staleLead} ref={reload} />
        ) : null}
        {revision === null ? null : asking ? (
          <div
            className="identifier-withdrawal-confirm"
            role="group"
            aria-label={restorePointCopy.confirmGroup}
          >
            <p tabIndex={-1} ref={question}>
              {restorePointCopy.question}
            </p>
            <div>
              {/* aria-disabled, not disabled, keeps focus on the button while it deletes;
                  remove refuses a second press while one is sending. */}
              <Button
                type="button"
                variant="danger"
                aria-disabled={pending || undefined}
                onClick={() => void remove(revision)}
              >
                {pending ? restorePointCopy.sending : restorePointCopy.confirm}
              </Button>
              <Button
                type="button"
                disabled={pending}
                onClick={() => {
                  focusNext.current = 'trigger'
                  setState({ kind: 'idle' })
                }}
              >
                {restorePointCopy.keep}
              </Button>
            </div>
          </div>
        ) : (
          <div className="settings-password-actions">
            <button
              type="button"
              className="button-danger"
              aria-describedby={descriptionId('restore-point')}
              ref={trigger}
              onClick={() => {
                focusNext.current = 'question'
                setState({ kind: 'confirming' })
              }}
            >
              {restorePointCopy.trigger}
            </button>
          </div>
        )}
      </div>
    </FieldRow>
  )
}
