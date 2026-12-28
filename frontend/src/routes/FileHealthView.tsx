import { Link, Navigate, useNavigate } from '@tanstack/react-router'
import { useEffect, useId, useRef } from 'react'

import type { FileHealthKind, FileHealthWork, LibrarySearch } from '../api/http'
import { FilesOnDisk, FilesToCheckLink } from '../components/FilesOnDisk'
import { LibraryViewSwitch } from '../components/LibraryViewSwitch'
import { ListPager } from '../components/ListControls'
import { MediaHealthRows } from '../components/MediaHealth'
import { SettingsPathText } from '../components/SettingsPathText'
import { bookSearch } from '../coverDecision'
import { useFileCensus } from '../fileCensus'
import {
  ebookEncryptedGuidance,
  excludedGuidance,
  excludedLabels,
  fileHealthLabels,
} from '../labels'
import { boundedSearchName, workCount } from '../libraryWork'
import { queryWorkClass, useRetainedQuery } from '../queryWork'
import { routeFailureCopy } from '../routeFailure'
import { libraryRoute, usePreparation, useReviewContext } from '../router'

// Library's File health view (#1343): every work with a finding about its
// files, under the number of works for each kind, then the files in the library
// folder (#1344). Read only; the works carry no path or file name.

const copy = {
  heading: 'File health',
  loading: 'Loading file health…',
  empty: 'No work has a finding.',
  gone: 'No work has this finding any more.',
  all: 'All',
  kinds: 'Findings',
}
// The server's page size.
const pageSize = 50
const isPhone = () =>
  typeof window.matchMedia === 'function' && window.matchMedia('(max-width: 760px)').matches

/** The Works search that opens the work, as the server names its row. */
const workSearch = (link: NonNullable<FileHealthWork['link']>, title: string): LibrarySearch =>
  link.key === 'preview'
    ? bookSearch(link.value)
    : { lens: 'all', q: boundedSearchName(title), work: link.value }

/** What is wrong with the work's files, and what the owner can do. */
function Finding({ label, reason, recovery }: { label: string; reason: string; recovery: string }) {
  return (
    <li>
      <strong>{label}</strong>
      <span>{reason}</span>
      <p>
        <SettingsPathText text={recovery} />
      </p>
    </li>
  )
}

function Work({ work }: { work: FileHealthWork }) {
  const { preparation, excluded } = work
  return (
    <li>
      <h3>
        {work.link ? (
          <Link to="/library" search={workSearch(work.link, work.title)}>
            <bdi>{work.title}</bdi>
          </Link>
        ) : (
          <bdi>{work.title}</bdi>
        )}
      </h3>
      <ul className="names-work-authors">
        {work.authors.map((author, i) => (
          <li key={`${author}-${String(i)}`}>
            <bdi>{author}</bdi>
          </li>
        ))}
        <li>
          <bdi>{work.libraryName}</bdi>
        </li>
      </ul>
      <div className="library-work-media-health">
        <ul>
          <MediaHealthRows observations={work.mediaHealth} rules={false} />
          {work.ebookEncrypted ? (
            <Finding label={fileHealthLabels.ebook_encrypted} {...ebookEncryptedGuidance} />
          ) : null}
          {preparation ? (
            <Finding
              label={fileHealthLabels[preparation.status]}
              reason={preparation.reason}
              recovery={preparation.recovery}
            />
          ) : null}
          {excluded ? (
            <Finding label={excludedLabels[excluded.reason]} {...excludedGuidance(excluded)} />
          ) : null}
        </ul>
      </div>
    </li>
  )
}

export default function FileHealthView() {
  const search = libraryRoute.useSearch()
  const navigate = useNavigate({ from: '/library' })
  const { http } = useReviewContext()
  const noLibraryConnected = usePreparation().data?.libraries.length === 0
  const id = useId()
  const { kind, page = 1 } = search
  // The page on screen stays while another kind or page reads, under the kind
  // it was read for.
  const read = useRetainedQuery({
    queryKey: ['file-health', kind ?? '', page] as const,
    queryFn: async (context) => ({
      kind,
      page,
      ...(await http.getFileHealth(kind, page, context.signal, queryWorkClass(context))),
    }),
    retry: false,
  })
  const census = useFileCensus(http)
  const files = useRef<HTMLHeadingElement>(null)
  const go = (next: { kind?: FileHealthKind | undefined; page?: number }, resetScroll: boolean) =>
    navigate({
      search: {
        lens: search.lens,
        view: 'file_health',
        ...(next.kind ? { kind: next.kind } : {}),
        ...(next.page && next.page > 1 ? { page: next.page } : {}),
      },
      resetScroll,
    })
  // A page move, and on a phone a choice of kind, puts focus on the works'
  // heading once they are on screen: the button that moved is far from them,
  // or gone.
  const works = useRef<HTMLHeadingElement>(null)
  const moving = useRef(false)
  const settled = !read.isPending && !read.isPlaceholderData
  useEffect(() => {
    if (!moving.current || !settled) return
    moving.current = false
    works.current?.focus()
  }, [kind, page, settled])
  const turn = (to: number) => {
    moving.current = true
    void go({ kind, page: to }, false)
  }
  const choose = (next: FileHealthKind | undefined) => {
    if (next === kind) return
    moving.current = isPhone()
    void go({ kind: next }, !moving.current)
  }

  const heading = (
    <header className="library-header">
      <div className="library-title">
        <h1 data-route-focus tabIndex={-1}>
          Library
        </h1>
        <LibraryViewSwitch view="file_health" />
      </div>
    </header>
  )
  if (noLibraryConnected)
    return (
      <div className="library-page variant-m-workspace">
        {heading}
        <p className="covers-empty">
          No works yet. Add a library in{' '}
          <Link to="/settings" search={{ group: 'libraries' }}>
            Settings
          </Link>
          .
        </p>
      </div>
    )
  if (!read.data)
    return (
      <div className="library-page variant-m-workspace">
        {heading}
        {read.isError ? (
          <>
            <div className="covers-failure" role="alert">
              <p>{routeFailureCopy(read.error).message}</p>
              <button type="button" onClick={() => void read.refetch()}>
                Reload
              </button>
            </div>
            <FilesOnDisk census={census} heading={files} />
          </>
        ) : (
          <p role="status">{copy.loading}</p>
        )}
      </div>
    )
  const shown = read.data
  const pages = Math.max(1, Math.ceil(shown.total / pageSize))
  // Works leave the list as their files are put right, so an address can name
  // a page past the last one.
  if (settled && page > pages)
    return (
      <Navigate
        to="/library"
        search={{
          lens: search.lens,
          view: 'file_health',
          ...(kind ? { kind } : {}),
          ...(pages > 1 ? { page: pages } : {}),
        }}
        replace
      />
    )
  const empty = shown.works === 0
  const kinds = [
    ...shown.counts,
    ...(kind && !shown.counts.some((count) => count.kind === kind) ? [{ kind, works: 0 }] : []),
  ]
  const kindRow = (value: FileHealthKind | undefined, count: number) => (
    <li key={value ?? ''} className={value === kind ? 'is-current' : undefined}>
      <button type="button" aria-pressed={value === kind} onClick={() => choose(value)}>
        <span className="file-health-kind">{value ? fileHealthLabels[value] : copy.all}</span>{' '}
        <span className="names-row-works">{workCount(count)}</span>
      </button>
    </li>
  )
  return (
    <div className="library-page variant-m-workspace">
      {heading}
      <div
        className={`library-workspace names-compare file-health${empty ? ' names-compare-empty' : ''}`}
      >
        <section className="library-works names-side" aria-labelledby={`${id}-title`}>
          <div className="library-works-heading">
            <h2 id={`${id}-title`}>{copy.heading}</h2>
            {empty ? null : <span>{workCount(shown.works)}</span>}
            <FilesToCheckLink census={census} heading={files} />
          </div>
          {empty ? (
            <p className="covers-empty">{copy.empty}</p>
          ) : (
            <ul className="names-list file-health-kinds" aria-label={copy.kinds}>
              {kindRow(undefined, shown.works)}
              {kinds.map((count) => kindRow(count.kind, count.works))}
            </ul>
          )}
        </section>
        {empty ? null : (
          <section
            className="workspace-detail file-health-works"
            aria-labelledby={`${id}-works`}
            aria-busy={read.isPlaceholderData || undefined}
          >
            <h2 id={`${id}-works`} ref={works} tabIndex={-1}>
              {shown.kind ? fileHealthLabels[shown.kind] : copy.all}
            </h2>
            {shown.items.length ? (
              <ol>
                {shown.items.map((work) => (
                  <Work key={work.key} work={work} />
                ))}
              </ol>
            ) : (
              <p className="covers-empty">{copy.gone}</p>
            )}
            {pages > 1 ? (
              <ListPager
                page={shown.page}
                previous={shown.page > 1 ? { go: () => turn(shown.page - 1) } : undefined}
                next={shown.page < pages ? { go: () => turn(shown.page + 1) } : undefined}
                busy={read.isPlaceholderData}
              />
            ) : null}
          </section>
        )}
      </div>
      <FilesOnDisk census={census} heading={files} />
    </div>
  )
}
