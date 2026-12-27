// A Library work without an open review case: its summary, its recorded
// evidence and the sources consulted for it. Moved out of the Library route
// under the route-size rule (#1571).
import { useRef } from 'react'
import { BuildMismatchError } from '../api/http'
import type { LibraryWorkView, ProviderOutcomeView, ReportEvidenceView } from '../api/http'
import { BookMark } from '../components/BookMark'
import { MediaHealth } from '../components/MediaHealth'
import { RecordingIdentityBasis } from '../components/RecordingIdentityBasis'
import { SettingsPathText } from '../components/SettingsPathText'
import { StaleBuildRead } from '../components/StaleBuildRead'
import { formatRunningTime } from '../dates'
import { retryInPlace } from '../focusAfterRetry'
import { FormattedDescription } from '../descriptionFormatting'
import { valueText } from '../fieldDecision'
import {
  audioSurfaceLabels,
  claimBasisLabels,
  claimKindLabels,
  destinationLabel,
  fieldStateLabels,
  sourceLookupLabel,
  mediaKindLabels,
  performanceTypeLabel,
  preparationStageLabels,
  preparationStatusLabels,
  sourceStatusLabel,
  standaloneLabelStatuses,
} from '../labels'
import { authorLine, reportEvidenceUrl } from '../libraryWork'
import { queryWorkClass, useRequiredQuery as useQuery } from '../queryWork'
import { useAudiobookshelfPage } from '../audiobookshelfPage'
import { AudiobookshelfLink } from '../components/AudiobookshelfLink'
import { useReviewContext } from '../router'
import { FindThisBookEntry } from './FindThisBook'

const chapterSpan = (start: number, end: number) => {
  const clock = (value: number) => {
    const seconds = Math.floor(value / 1000)
    const parts = [Math.floor(seconds / 3600), Math.floor((seconds % 3600) / 60), seconds % 60]
    return parts.map((part) => String(part).padStart(2, '0')).join(':')
  }
  return `${clock(start)} – ${clock(end)}`
}
// A claim's role is the source's own words, shown as written; a role the
// source supplied as unsafe or oversized text reads as such, never as its digest.
const claimRole = (role: string) =>
  /^(?:unsafe|oversized)-source-text-sha256:/u.test(role) ? 'role not shown' : role
// One Recorded evidence row, as it reads. Only a valid running time reads in
// hours and minutes and only a valid performance reads as a word; any other
// claim keeps its recorded text. An oversized value is retained as its
// beginning only, so it says so rather than reading as the whole (#1290).
const evidenceRow = (claim: ReportEvidenceView) => {
  const valid = claim.state === 'valid'
  const value =
    (claim.kind === 'duration' && valid ? formatRunningTime(claim.value) : null) ??
    (claim.kind === 'performance_type' && valid ? performanceTypeLabel(claim.value) : claim.value)
  return {
    term: `${claimKindLabels[claim.kind]}${claim.role ? ` · ${claimRole(claim.role)}` : ''}`,
    value: `${value}${claim.state === 'oversized' ? '…' : ''}`,
    note: `${claimBasisLabels[claim.basis]}${valid ? '' : ` · ${fieldStateLabels[claim.state]}`}${
      claim.state === 'oversized' ? ' · Only the beginning is shown' : ''
    }`,
    passage: claim.passage,
  }
}
// Rows that would read the same show once, the first in the report's order:
// two claims can differ only in what the row does not show, such as the
// record's own text behind one dramatisation (#2073). What is stored is
// unchanged; only the reading is.
const evidenceRows = (claims: readonly ReportEvidenceView[]) => {
  const rows = new Map<string, ReturnType<typeof evidenceRow>>()
  for (const row of claims.map(evidenceRow)) {
    const key = JSON.stringify([row.term, row.value, row.note])
    // The first passage found stands for a value read more than once.
    if (!rows.get(key)?.passage) rows.set(key, row)
  }
  return [...rows]
}
// Two surfaces, one disclosure. The review comparison carries the protected
// evidence footer -- one line, no subtitle -- while the work summary, which is
// not a comparison, keeps naming what it consulted.
export function WorkSources({
  outcomes,
  comparison = false,
}: {
  outcomes: readonly ProviderOutcomeView[]
  comparison?: boolean
}) {
  if (!outcomes.length) return null
  const lookups = `${String(outcomes.length)} ${outcomes.length === 1 ? 'lookup' : 'lookups'}`
  return (
    <details className="work-sources">
      <summary>
        {comparison ? (
          <span>{`${String(outcomes.length)} source ${outcomes.length === 1 ? 'lookup' : 'lookups'}`}</span>
        ) : (
          <>
            <span>Sources</span>
            <small>{lookups}</small>
          </>
        )}
      </summary>
      <ul>
        {outcomes.map((outcome, index) => (
          <li key={`${outcome.provider}:${outcome.laneKind}:${outcome.status}:${String(index)}`}>
            <strong>{outcome.provider}</strong>
            <b>{sourceStatusLabel(outcome)}</b>
            <span>{outcome.reason}</span>
            <small>
              {sourceLookupLabel(outcome)} · {String(outcome.providerRequests)}{' '}
              {outcome.providerRequests === 1 ? 'request' : 'requests'}
            </small>
          </li>
        ))}
      </ul>
    </details>
  )
}

// One read of the work's report, shared by its header and its evidence.
const useReportDetail = (detailUrl: string) => {
  const { http } = useReviewContext()
  return useQuery({
    queryKey: ['library-report', detailUrl],
    queryFn: (queryContext) =>
      http.getReportDetail(detailUrl, queryContext.signal, queryWorkClass(queryContext)),
    staleTime: 15_000,
    retry: false,
  })
}

// The evidence a work with no review case carries. It is recorded, retained,
// and -- until this read -- reachable from nowhere in the browser: an audiobook
// acquires no case, so `detail_url` on its row is the only route it has.
// Read-only by construction: nothing here proposes, decides, or writes.
function WorkEvidence({ detailUrl }: { detailUrl: string }) {
  const report = useReportDetail(detailUrl)
  // Try again, or Reload once the tab is on an earlier build.
  const evidenceRetry = useRef<HTMLButtonElement>(null)
  const evidenceHeading = useRef<HTMLHeadingElement>(null)
  // Until the evidence is read, its loading line, failure and Reload share one
  // region, which holds focus while a Try again reads.
  const evidenceStatus = useRef<HTMLDivElement>(null)
  if (!report.isSuccess)
    return (
      <div ref={evidenceStatus} tabIndex={-1}>
        {report.isPending ? (
          <p role="status" className="library-work-summary-reason">
            Loading recorded evidence…
          </p>
        ) : report.error instanceof BuildMismatchError ? (
          <StaleBuildRead lead="Recorded evidence was not loaded." ref={evidenceRetry} />
        ) : (
          <p role="alert" className="library-work-summary-reason">
            Recorded evidence could not be loaded.{' '}
            <button
              ref={evidenceRetry}
              type="button"
              onClick={() =>
                retryInPlace(
                  () => evidenceStatus.current,
                  () => report.refetch(),
                  (result) => (result.isSuccess ? evidenceHeading.current : evidenceRetry.current),
                )
              }
            >
              Try again
            </button>
          </p>
        )}
      </div>
    )
  const data = report.data
  return (
    <section className="library-work-evidence" aria-label="Recorded evidence">
      <h3 ref={evidenceHeading} tabIndex={-1}>
        Recorded evidence
      </h3>
      <RecordingIdentityBasis
        value={data.recordingIdentityBasis}
        admission={data.recordingAdmissionBasis}
        scope={data.audiobookReviewScope}
        offered={[]}
      />
      {data.evidence.length === 0 ? null : (
        <dl className="library-work-values">
          {evidenceRows(data.evidence).map(([key, row]) => (
            <div key={key}>
              <dt>{row.term}</dt>
              <dd>
                <bdi>{row.value}</bdi>
                <small>
                  {row.note}
                  {row.passage ? (
                    <>
                      : “<bdi>{row.passage}</bdi>”
                    </>
                  ) : null}
                </small>
              </dd>
            </div>
          ))}
        </dl>
      )}
      {data.evidenceTruncated ? (
        <p role="status">Only the first {String(data.evidence.length)} values are shown.</p>
      ) : null}
      {data.mediaHealth.length || data.sidecarsSetAside.length ? (
        <MediaHealth observations={data.mediaHealth} setAside={data.sidecarsSetAside} />
      ) : null}
      <p className="library-work-cover-presence">
        {data.coverPresent
          ? `Embedded cover art is present${
              data.coverSurface ? ` (${audioSurfaceLabels[data.coverSurface]})` : ''
            }.`
          : 'No embedded cover art was recorded.'}
      </p>
      {data.chapters.length ? (
        <details className="library-work-chapters">
          <summary>
            Chapters ({String(data.chapters.length)}
            {data.chaptersTruncated ? ', not all shown' : ''})
          </summary>
          <ol>
            {data.chapters.map((chapter) => (
              <li key={chapter.ordinal}>
                <bdi>{chapter.title ?? `Chapter ${String(chapter.ordinal)}`}</bdi>
                <small>{chapterSpan(chapter.startMilliseconds, chapter.endMilliseconds)}</small>
              </li>
            ))}
          </ol>
        </details>
      ) : null}
    </section>
  )
}

// A work with no case has no Evidence or History in its header, so its one
// work action is Find this book or its link (#1477, L1). The link belongs to
// the report's catalogue address, which the work's own report names.
function WorkActions({ work, detailUrl }: { work: LibraryWorkView; detailUrl: string }) {
  const report = useReportDetail(detailUrl)
  const address = report.data && {
    connection: report.data.connection,
    library: report.data.library,
    item: report.data.item,
  }
  const page = useAudiobookshelfPage(address)
  return (
    <FindThisBookEntry
      address={address}
      addressFailed={report.isError && !report.isFetching}
      readAddress={() => void report.refetch()}
      row={work}
      work={work}
      wrap={(entry) =>
        entry || page ? (
          <nav className="selected-work-diagnostics" aria-label="Work actions">
            {entry}
            {page ? <AudiobookshelfLink className="work-action" page={page} /> : null}
          </nav>
        ) : null
      }
    />
  )
}

export function WorkSummary({ work }: { work: LibraryWorkView }) {
  const summary = work.summary
  const evidenceUrl = reportEvidenceUrl(work)
  return (
    <>
      <header className="selected-work-header" tabIndex={-1} data-route-focus="true">
        <BookMark title={work.title} cover={work.cover} />
        <div>
          <h2>
            <bdi>{work.title}</bdi>
          </h2>
          <p>
            <bdi>{authorLine(work)}</bdi> · {work.libraryDisplayName ?? work.library} ·{' '}
            {mediaKindLabels[work.mediaKind]}
          </p>
        </div>
        {evidenceUrl ? <WorkActions work={work} detailUrl={evidenceUrl} /> : null}
      </header>
      <p className="library-work-summary-reason" role="status">
        {summary?.reason ?? 'Nothing to decide for this work.'}
      </p>
      {work.preparation ? (
        <aside className="comparison-notice" aria-label="Preparation notice">
          <p>
            <strong>
              {preparationStatusLabels[work.preparation.status]}
              {standaloneLabelStatuses.has(work.preparation.status)
                ? null
                : ` ${preparationStageLabels[work.preparation.stage]}`}
            </strong>
          </p>
          <p>
            {work.preparation.reason} <SettingsPathText text={work.preparation.recovery} />
          </p>
        </aside>
      ) : null}
      {summary?.fields.length ? (
        <dl className="library-work-values">
          {summary.fields.map((field) => (
            <div key={field.destination}>
              <dt>{destinationLabel(field.destination)}</dt>
              <dd>
                {field.state === 'value' && field.destination === 'description' ? (
                  <FormattedDescription value={field.formatted ?? field.value}>
                    {field.value}
                  </FormattedDescription>
                ) : field.state === 'value' ? (
                  <bdi>{valueText(field.destination, field.value)}</bdi>
                ) : (
                  field.value
                )}
              </dd>
            </div>
          ))}
        </dl>
      ) : null}
      {evidenceUrl ? <WorkEvidence detailUrl={evidenceUrl} /> : null}
      <WorkSources outcomes={work.preparationOutcomes} />
    </>
  )
}
