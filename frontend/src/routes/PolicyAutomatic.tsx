// The active decision mode and prepared work are independent of the notebook draft.
import { useState, type ComponentProps } from 'react'
import { Link } from '@tanstack/react-router'

import { BuildMismatchError, type PolicyStateView } from '../api/http'
import { RowGroup } from '../components/RowGroups'
import { StaleBuildRead } from '../components/StaleBuildRead'
import { destinationLabel } from '../labels'
import { useLibraryName } from '../libraryNames'
import { fields, fieldDefaults } from '../policyFields'
import { queryWorkClass, useRequiredQuery as useQuery } from '../queryWork'
import { useReviewContext } from '../router'
import { writesEnabled, writesOffSentence } from '../writeConsent'
import { PolicySafety } from './PolicySafety'

export const PolicyAutomatic = ({
  state,
  ...safety
}: Omit<ComponentProps<typeof PolicySafety>, 'writeStatus' | 'reviewScopeKnown' | 'reviewScope'> & {
  state: PolicyStateView
}) => {
  const { http } = useReviewContext()
  const [showChanges, setShowChanges] = useState(false)
  const consent = useQuery({
    queryKey: ['activity', 'policy-summary'],
    queryFn: (context) => http.getActivityConsent(context.signal, queryWorkClass(context)),
    retry: false,
  })
  const prepared = useQuery({
    queryKey: ['activity', 'policy-prepared', state.policy_id],
    queryFn: (context) =>
      http.getActivityPermissionReadiness(context.signal, queryWorkClass(context)),
    enabled: false,
    refetchOnWindowFocus: false,
    retry: false,
  })
  // Failed refreshes must not keep presenting an earlier permission or count as current.
  const current = consent.isError ? undefined : consent.data
  const libraryName = useLibraryName(
    http,
    Boolean(current?.configured_libraries.length) || showChanges,
  ).name
  const writeStatus = current
    ? writesOffSentence(
        current,
        current.capabilities
          .filter((item) => item.destinations.some((entry) => entry.consented))
          .map((item) => item.library),
        libraryName,
        current.paused,
      ) +
      current.capabilities
        .filter((library) => library.destinations.some(writesEnabled))
        .flatMap((library) => {
          const waiting = library.destinations.filter(
            (entry) =>
              !entry.consented && (entry.state === 'allowed' || entry.state === 'not_ready'),
          )
          const held = library.destinations.filter(
            (entry) => entry.state !== 'allowed' && entry.state !== 'not_ready',
          )
          return [
            ...(waiting.length
              ? [
                  ` ${libraryName(library.library)}: ${waiting.map((entry) => destinationLabel(entry.destination)).join(', ')} ${waiting.length === 1 ? 'needs' : 'need'} write permission.`,
                ]
              : []),
            ...(held.length
              ? [
                  ` ${libraryName(library.library)}: writes to ${held.map((entry) => destinationLabel(entry.destination)).join(', ')} are held.`,
                ]
              : []),
          ]
        })
        .join('')
    : consent.isPending
      ? 'Loading write status…'
      : 'Write status is unavailable.'
  const automaticFields = fields.filter(
    (field) =>
      (state.profile.destinations[field.key] ?? fieldDefaults[field.key]?.destination) ===
      'automatic',
  ).length
  const counted = current?.configured_libraries.every((library) => library.prepared != null)
  const libraries = counted
    ? current?.configured_libraries.map((library) => ({
        library: library.library,
        automatic: (library.prepared?.automatic ?? 0) - (library.prepared?.stale_manifest ?? 0),
        human: library.prepared?.human ?? 0,
      }))
    : undefined
  const automatic = libraries?.reduce((sum, library) => sum + library.automatic, 0)
  const human = libraries?.reduce((sum, library) => sum + library.human, 0)
  const plan = prepared.isError ? undefined : prepared.data?.plan
  const groups = plan?.groups.filter((group) => group.kind === 'automatic')
  const count = groups?.reduce((sum, group) => sum + group.count, 0)
  const stale =
    consent.error instanceof BuildMismatchError || prepared.error instanceof BuildMismatchError
  return (
    <section className="cm-policy-automatic" aria-label="Active Automatic policy">
      <div className="cm-policy-summary">
        <div>
          <PolicySafety
            {...safety}
            writeStatus={writeStatus}
            // A read paused offline has not answered either.
            reviewScopeKnown={current !== undefined && consent.fetchStatus === 'idle'}
            reviewScope={() => void consent.refetch()}
          />
          <p>
            {automaticFields} of {fields.length} field rules{' '}
            {automaticFields === 1 ? 'uses' : 'use'} Automatic in the active policy.
          </p>
        </div>
        <p className="cm-policy-write-status">{writeStatus}</p>
        <div className="cm-policy-prepared-counts">
          <p>
            {stale
              ? 'Prepared automatic changes are unavailable.'
              : automatic === undefined
                ? consent.isPending
                  ? 'Loading prepared changes…'
                  : 'Prepared automatic changes are unavailable.'
                : automatic === 0
                  ? 'No automatic changes are prepared.'
                  : `${automatic.toLocaleString('en-US')} automatic ${automatic === 1 ? 'change' : 'changes'} prepared.`}
          </p>
          {!stale && human ? (
            <p>
              {human.toLocaleString('en-US')} prepared {human === 1 ? 'change was' : 'changes were'}{' '}
              chosen by you.
            </p>
          ) : null}
        </div>
      </div>
      {stale ? (
        <StaleBuildRead lead="Current prepared changes and write status could not be loaded." />
      ) : (
        <>
          {consent.isError ? (
            <button type="button" onClick={() => void consent.refetch()}>
              Retry write status and counts
            </button>
          ) : null}
          <button
            type="button"
            aria-expanded={showChanges}
            aria-controls="policy-prepared-changes"
            onClick={() => {
              if (!showChanges) void prepared.refetch()
              setShowChanges(!showChanges)
            }}
          >
            {showChanges ? 'Hide changes' : 'See changes'}
          </button>
          {showChanges ? (
            <section id="policy-prepared-changes" aria-labelledby="policy-prepared-heading">
              <h2 id="policy-prepared-heading" className="sr-only">
                Prepared automatic changes
              </h2>
              {prepared.isFetching ? (
                <p>Loading prepared automatic changes…</p>
              ) : prepared.isError || !plan ? (
                <>
                  <p>
                    {prepared.isError
                      ? 'Prepared changes could not be loaded.'
                      : 'The active policy changed. Check prepared changes again.'}
                  </p>
                  <button type="button" onClick={() => void prepared.refetch()}>
                    Retry prepared changes
                  </button>
                </>
              ) : (
                <>
                  <p>
                    {count === 0
                      ? 'No automatic changes are prepared.'
                      : `${(count ?? 0).toLocaleString('en-US')} automatic ${count === 1 ? 'change' : 'changes'} prepared at this check.`}{' '}
                    These use the active policy. Reviewing them grants no permission.
                  </p>
                  {groups?.map((group) => (
                    <section
                      className="policy-preview-library cm-policy-prepared"
                      key={`${group.library}:${group.destination}`}
                    >
                      <h3>
                        {libraryName(group.library)} · {destinationLabel(group.destination)}
                      </h3>
                      <RowGroup
                        label="Chosen automatically"
                        count={`${group.count.toLocaleString('en-US')} ${group.count === 1 ? 'change' : 'changes'}`}
                        open
                        rows={group.rows.map((row) => ({
                          work: row.work,
                          aside: row.authors,
                          values: [
                            { label: 'Current', value: row.current },
                            { label: 'New', value: row.new },
                          ],
                          why: row.reason,
                        }))}
                      />
                      {group.count > group.rows.length ? (
                        <p>
                          {(group.count - group.rows.length).toLocaleString('en-US')} more{' '}
                          {group.count - group.rows.length === 1 ? 'change is' : 'changes are'} not
                          shown here. Activity has the full write-plan download.
                        </p>
                      ) : null}
                    </section>
                  ))}
                </>
              )}
            </section>
          ) : null}
        </>
      )}
      <Link
        to="/activity"
        search={{ eventType: 'all', rangeDays: 30, page: 1, pageSize: 25 }}
        hash="activity-consent"
      >
        Review write permissions in Activity
      </Link>
    </section>
  )
}
