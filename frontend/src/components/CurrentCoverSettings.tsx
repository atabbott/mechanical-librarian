import { queryWorkClass, useRequiredQuery as useQuery } from '../queryWork'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { useRef, useState } from 'react'

import { BuildMismatchError, refusalCopy, uncertainWriteOutcome } from '../api/http'
import type { ReviewHttp, SettingsView } from '../api/http'
import { offOn } from '../fieldControls'
import type { Segment } from '../fieldControls'
import { focusAfterRetry, retryInPlace } from '../focusAfterRetry'
import { FieldRow } from './FieldRow'
import { SegmentedControl } from './SegmentedControl'
import { StaleBuildRead } from './StaleBuildRead'
import { tasteSwitchingId } from '../tasteSections'

// Policy's Current covers (#1363, ADR-0093): when a current cover may be
// replaced, and whether an edition's cover is preferred. The two settings are
// owner settings, saved with their own button, never with the policy.

type Preferences = SettingsView['document']['cover_preferences']
type Protection = Preferences['current_protection']
const protections: readonly Segment<Protection>[] = [
  { value: 'protected', label: 'Only with a fault' },
  { value: 'unprotected', label: 'When another is preferred' },
  { value: 'proposals_only', label: 'Never' },
]
// What each setting does today: Automatic replaces only an ebook's confirmed
// cover, with a larger copy of the same picture; every other replacement is a
// suggestion (ADR-0093, #1418).
const protectionLines = {
  protected:
    'A confirmed ebook cover is replaced by a sharper copy of the same picture. Any other fault gets a suggested replacement.',
  unprotected:
    'A confirmed ebook cover is replaced by a sharper copy of the same picture. Any other fault or preferred cover gets a suggestion, even over a cover you set in Audiobookshelf.',
  proposals_only:
    'Covers are never replaced automatically. A cover with a fault gets a suggested replacement.',
} satisfies Record<Protection, string>
const headingId = 'current-covers-heading'
// A section's three states, in the shapes the other settings sections use:
// loading, a read that failed (with Retry or Reload), and a save that failed.
const loadFailed = 'Cover settings could not be loaded.'
const saveFailed = 'Cover settings were not saved. Reload them, then try again.'
type Draft = Pick<Preferences, 'current_protection' | 'prefer_edition'>
const draftOf = (preferences: Preferences): Draft => ({
  current_protection: preferences.current_protection,
  prefer_edition: preferences.prefer_edition,
})

export const CurrentCoverSettings = ({ http }: { http: ReviewHttp }) => {
  const query = useQuery({
    queryKey: ['settings'],
    queryFn: (queryContext) => http.getSettings(queryContext.signal, queryWorkClass(queryContext)),
    retry: false,
  })
  const settingsRetry = useRef<HTMLButtonElement>(null)
  return (
    <section id="current-covers" className="cm-policy-settings" aria-labelledby={headingId}>
      <div className="cm-policy-settings-intro">
        <h3 id={headingId} tabIndex={-1}>
          Current covers
        </h3>
      </div>
      {query.isPending ? (
        <p role="status">Loading cover settings…</p>
      ) : query.error instanceof BuildMismatchError ? (
        <StaleBuildRead lead={loadFailed} ref={settingsRetry} />
      ) : query.isError ? (
        <div role="alert">
          <p>{loadFailed}</p>
          <button
            ref={settingsRetry}
            onClick={() => {
              const heading = () => document.getElementById(headingId)
              retryInPlace(
                heading,
                () => query.refetch(),
                (result) => (result.isSuccess ? heading() : settingsRetry.current),
              )
            }}
          >
            Retry cover settings
          </button>
        </div>
      ) : (
        <Editor http={http} view={query.data} />
      )}
    </section>
  )
}

const Editor = ({ http, view }: { http: ReviewHttp; view: SettingsView }) => {
  const cache = useQueryClient()
  const [base, setBase] = useState(view.document)
  const [draft, setDraft] = useState<Draft>(draftOf(view.document.cover_preferences))
  // A save that may have committed: the saved settings are reloaded, so the
  // draft and its note describe what was actually saved.
  const [unconfirmed, setUnconfirmed] = useState(false)
  const reloadButton = useRef<HTMLButtonElement>(null)
  const [staleLead, setStaleLead] = useState<string | null>(null)
  const mutation = useMutation({
    mutationFn: () =>
      http.writeSettings({
        expected_revision: base.revision,
        document: {
          ...base,
          revision: base.revision + 1,
          // Never turns Switching by taste back to Suggest only in the same
          // save; lifting Never later leaves it there, and Automatic goes
          // through Taste profile's preview again (#1372 PR 5).
          cover_preferences: {
            ...base.cover_preferences,
            ...draft,
            ...(draft.current_protection === 'proposals_only'
              ? { taste_switching: 'suggest_only' as const }
              : {}),
          },
        },
        secrets: [],
      }),
    retry: false,
    onMutate: () => setUnconfirmed(false),
    onSuccess: (saved) => {
      setBase(saved.document)
      cache.setQueryData(['settings'], saved)
    },
    onError: (error) => {
      if (error instanceof BuildMismatchError) {
        setStaleLead(saveFailed)
        return
      }
      if (!uncertainWriteOutcome(error)) return
      setUnconfirmed(true)
      reload.mutate('unconfirmed')
    },
  })
  const locked = view.authority === 'file'
  // Another save moved the server past this editor's base. After this editor's
  // own save the base leads the cached view for a render; that is not stale.
  const stale = view.document.revision > base.revision
  const changed = JSON.stringify(draft) !== JSON.stringify(draftOf(base.cover_preferences))
  const reload = useMutation<SettingsView, Error, 'owner' | 'unconfirmed'>({
    mutationFn: () => http.getSettings(),
    retry: false,
    onSuccess: (fresh, source) => {
      cache.setQueryData(['settings'], fresh)
      setBase(fresh.document)
      setDraft(draftOf(fresh.document.cover_preferences))
      if (source === 'owner') setUnconfirmed(false)
      mutation.reset()
      if (source === 'owner' && document.activeElement === reloadButton.current) {
        document.getElementById(headingId)?.focus()
      }
    },
    onError: (error) => {
      if (error instanceof BuildMismatchError) setStaleLead(loadFailed)
      focusAfterRetry(() => reloadButton.current)
    },
  })
  // Another section's save moved the settings revision. With nothing unsaved
  // here, the newer settings are taken as they are; only unsaved edits are
  // stale, and say so (#1363).
  if (
    view.document.revision > base.revision &&
    !changed &&
    !unconfirmed &&
    !mutation.isPending &&
    !reload.isPending
  ) {
    setBase(view.document)
    setDraft(draftOf(view.document.cover_preferences))
  }
  const saveHeld = mutation.isPending || reload.isPending || !changed || staleLead !== null
  const editing = locked || mutation.isPending || reload.isPending || stale
  const edit = (next: Draft) => {
    setDraft(next)
    setUnconfirmed(false)
    mutation.reset()
  }
  return (
    <div className="cm-policy-settings-editor">
      {locked ? (
        <div className="cm-policy-settings-note">
          <p>These settings are set in /data/config.json.</p>
        </div>
      ) : null}
      <FieldRow
        group
        wide
        title="Replace a current cover"
        changed={draft.current_protection !== base.cover_preferences.current_protection}
      >
        <SegmentedControl
          label="Replace a current cover"
          options={protections}
          value={draft.current_protection}
          disabled={editing}
          describedBy="current-covers-protection"
          onChange={(choice) => edit({ ...draft, current_protection: choice })}
        />
        <p id="current-covers-protection">{protectionLines[draft.current_protection]}</p>
      </FieldRow>
      {/* Taste profile's Switching, which it changes (#1372 PR 5, G1): its
          value is a link there, in the control column like the other rows'
          controls, named by the row and the value (#2015). */}
      <div className="settings-field-row">
        <div>
          <span className="settings-field-title">
            <strong id="current-covers-switching">Switching by taste</strong>
          </span>
        </div>
        <div className="settings-field-control">
          <Link
            className="cm-policy-settings-value"
            to="/library"
            search={{ lens: 'all', view: 'covers', tab: 'taste' }}
            hash={tasteSwitchingId}
            aria-labelledby="current-covers-switching current-covers-switching-value"
          >
            <span id="current-covers-switching-value">
              {/* Under Never, Suggest only is in force whatever is stored. */}
              {base.cover_preferences.taste_switching === 'automatic' &&
              base.cover_preferences.current_protection !== 'proposals_only'
                ? 'Automatic'
                : 'Suggest only'}
            </span>
            <svg viewBox="0 0 24 24" aria-hidden="true">
              <path d="m9 6 6 6-6 6" />
            </svg>
          </Link>
        </div>
      </div>
      <FieldRow
        group
        title="Prefer the edition's cover"
        changed={draft.prefer_edition !== base.cover_preferences.prefer_edition}
      >
        <SegmentedControl
          label="Prefer the edition's cover"
          options={offOn}
          value={draft.prefer_edition ? 'on' : 'off'}
          disabled={editing}
          onChange={(choice) => edit({ ...draft, prefer_edition: choice === 'on' })}
        />
        {draft.prefer_edition ? (
          <p>A cover from this book's edition is suggested over a cover of the book in general.</p>
        ) : null}
      </FieldRow>
      <div className="cm-policy-settings-footer">
        <button
          disabled={locked || stale}
          aria-disabled={saveHeld || undefined}
          aria-busy={mutation.isPending || undefined}
          onClick={() => {
            if (!saveHeld) mutation.mutate()
          }}
        >
          {mutation.isPending ? 'Saving cover settings…' : 'Save cover settings'}
        </button>
        <p role="status">
          {mutation.isSuccess
            ? 'Cover settings saved.'
            : changed
              ? 'Unsaved. Activating the policy does not save these.'
              : ''}
        </p>
      </div>
      {staleLead !== null ? (
        <StaleBuildRead key="stale" lead={staleLead} ref={reloadButton} />
      ) : mutation.isError || stale || unconfirmed ? (
        <div role="alert">
          <p>
            {!stale && unconfirmed
              ? 'No answer came back. Check whether the cover settings were saved before saving again.'
              : refusalCopy(stale ? null : mutation.error, saveFailed)}
          </p>
          <button
            ref={reloadButton}
            aria-disabled={reload.isPending || undefined}
            aria-busy={reload.isPending || undefined}
            onClick={() => {
              if (!reload.isPending) reload.mutate('owner')
            }}
          >
            {reload.isPending ? 'Reloading cover settings…' : 'Reload cover settings'}
          </button>
          {reload.isError ? <p>{loadFailed}</p> : null}
        </div>
      ) : null}
    </div>
  )
}
