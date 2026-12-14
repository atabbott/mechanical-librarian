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
import { formatDate } from '../dates'
import { descriptionId } from '../fieldControls'
import { timerDelay } from '../providerThrottling'
import { invalidateForegroundQueries, queryWorkClass, useRequiredQuery } from '../queryWork'
import { Button } from './Button'
import { FieldRow } from './FieldRow'
import { StaleBuildRead } from './StaleBuildRead'

/** Every word the restore point row shows, in one place (#2164, #2187). */
const restorePointCopy = {
  title: 'Restore point',
  description: (day: string | null) =>
    day === null
      ? 'A copy of the database from before an upgrade.'
      : `A copy of the database from before an upgrade, kept until ${day}.`,
  trigger: 'Delete restore point',
  question: 'Delete the restore point? It cannot be undone.',
  confirmGroup: 'Confirm delete restore point',
  confirm: 'Delete restore point',
  sending: 'Deleting…',
  keep: 'Keep restore point',
  done: 'The restore point was deleted.',
  changed: 'The restore point changed, so nothing was deleted. Press again to delete it.',
  unsafe:
    '/data/regeneration-backup is not a private folder Mechanical Librarian made, so nothing was deleted. Move it out of /data.',
  failed: 'The restore point was not deleted. Try again.',
  noAnswer: 'No answer came back. Try again.',
  staleLead: 'The restore point was not deleted.',
} as const

// The day the server deletes the restore point, kept on one line; none once
// it has passed, since the next check deletes it (#2187).
const keptUntil = (deletesAt: number | null, now: Date) =>
  deletesAt === null || deletesAt * 1000 <= now.getTime()
    ? null
    : formatDate(deletesAt, now).replaceAll(' ', '\u00a0')

/**
 * What Settings' restore point row shows. `confirming` keeps the revision the
 * question was asked about, so a newer restore point read meanwhile is never
 * deleted under it. `refused` is a refusal the server
 * gave before anything was deleted; `unconfirmed` is an answer that never
 * came back while the read after it still finds one kept; `stale` met a newer
 * server build.
 */
export type RestorePointState =
  | { kind: 'idle' }
  | { kind: 'confirming'; revision: string }
  | { kind: 'sending' }
  | { kind: 'done' }
  | { kind: 'refused'; text: string }
  | { kind: 'unconfirmed' }
  | { kind: 'stale' }

const restorePointKey = ['restore-point']

// A path in a line is set as code, and the folder's breaks after `/data/`, so
// a narrow column wraps it at the slash rather than inside a word.
const withPaths = (text: string) =>
  text.split(/(\/data(?:\/regeneration-backup)?)\b/).map((part, index) =>
    index % 2 === 0 ? (
      part
    ) : (
      <code key={index}>
        {part === '/data' ? (
          part
        ) : (
          <>
            /data/
            <wbr />
            regeneration-backup
          </>
        )}
      </code>
    ),
  )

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
  const row = useRef<HTMLDivElement>(null)
  // The kind this row last showed. A delete that ends while the row is on the
  // page moves focus to its outcome, even when the row was left and come back
  // to while it was sending; an outcome already there when the row mounts
  // moves nothing.
  const shown = useRef(state.kind)
  useEffect(() => {
    const was = shown.current
    shown.current = state.kind
    if (was === 'sending' && state.kind !== 'sending')
      focusNext.current =
        state.kind === 'done'
          ? 'status'
          : state.kind === 'stale'
            ? 'reload'
            : state.kind === 'idle'
              ? undefined
              : 'trigger'
    const target = focusNext.current
    if (target === undefined) return
    focusNext.current = undefined
    // Focus the owner moved elsewhere meanwhile, such as into the password
    // fields, stays there: only focus in this row, or dropped to the page, moves.
    const active = document.activeElement
    if (active !== null && active !== document.body && !row.current?.contains(active)) return
    const refs = { trigger, question, status, reload }
    refs[target].current?.focus()
  })

  const revision = query.data?.revision ?? null
  const deletesAt = query.data?.deletes_at ?? null
  // Re-read on the day, so a row left open drops a day that has passed.
  const [deadline, setDeadline] = useState(0)
  useEffect(() => {
    if (deletesAt === null || deletesAt * 1000 <= Date.now()) return
    const timer = window.setTimeout(
      () => setDeadline((value) => value + 1),
      timerDelay(deletesAt * 1000, Date.now()),
    )
    return () => window.clearTimeout(timer)
  }, [deletesAt, deadline])

  const remove = async (expected: string) => {
    // The page's state survives a remount, when this row's ref starts over.
    if (sending.current || state.kind === 'sending') return
    sending.current = true
    setPresses((value) => value + 1)
    setState({ kind: 'sending' })
    let next: RestorePointState = { kind: 'done' }
    try {
      try {
        await http.deleteRestorePoint(expected)
      } catch (error) {
        next = failure(error)
      }
      // An answer that never came back is settled by the read after it, and
      // the row says Deleting… until then: none kept means it went through.
      // The read runs even when the row was left meanwhile and nothing observes it.
      if (next.kind === 'unconfirmed') {
        await invalidateForegroundQueries(client, { queryKey: restorePointKey, refetchType: 'all' })
        if (client.getQueryData<RestorePointView>(restorePointKey)?.revision === null)
          next = { kind: 'done' }
      }
    } finally {
      sending.current = false
    }
    if (next.kind === 'done')
      client.setQueryData<RestorePointView>(restorePointKey, { revision: null, deletes_at: null })
    setState(next)
    if (next.kind !== 'stale' && next.kind !== 'unconfirmed')
      await invalidateForegroundQueries(client, { queryKey: restorePointKey })
  }

  // Nothing until a read has answered, or while none is kept. A later read
  // that fails keeps the last answer, so a lost delete answer still lands here.
  // While a delete is sending the row stays, so its outcome has a place to land.
  if (
    query.data === undefined ||
    (revision === null && state.kind !== 'done' && state.kind !== 'sending')
  )
    return null
  const asking = state.kind === 'confirming' || state.kind === 'sending'
  const pending = state.kind === 'sending'
  return (
    <FieldRow
      fieldId="restore-point"
      group
      title={restorePointCopy.title}
      description={restorePointCopy.description(keptUntil(deletesAt, new Date()))}
    >
      <div className="settings-password" ref={row}>
        {state.kind === 'done' ? (
          <p className="settings-password-status" role="status" tabIndex={-1} ref={status}>
            {restorePointCopy.done}
          </p>
        ) : state.kind === 'refused' || state.kind === 'unconfirmed' ? (
          <p key={presses} className="settings-field-error" role="alert">
            {state.kind === 'refused' ? withPaths(state.text) : restorePointCopy.noAnswer}
          </p>
        ) : state.kind === 'stale' ? (
          <StaleBuildRead lead={restorePointCopy.staleLead} ref={reload} />
        ) : null}
        {/* A tab on an earlier build can only reload, so it offers no Delete. */}
        {revision === null || state.kind === 'stale' ? null : asking ? (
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
                onClick={() => state.kind === 'confirming' && void remove(state.revision)}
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
                setState({ kind: 'confirming', revision })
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
