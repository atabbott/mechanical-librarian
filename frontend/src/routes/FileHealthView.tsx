import { Link, Navigate, useNavigate } from '@tanstack/react-router'
import { useEffect, useId, useRef, useState } from 'react'

import type {
  FileHealthKind,
  FileHealthView as FileHealthData,
  FileHealthWork,
  LibrarySearch,
  PreparationView,
} from '../api/http'
import { useAudiobookshelfPage } from '../audiobookshelfPage'
import { AudiobookshelfLink } from '../components/AudiobookshelfLink'
import { Dropdown } from '../components/Dropdown'
import { FilesOnDisk, FilesToCheckLink } from '../components/FilesOnDisk'
import { LibraryViewSwitch } from '../components/LibraryViewSwitch'
import { ListPager, ListSearch } from '../components/ListControls'
import { MediaHealthRows } from '../components/MediaHealth'
import { SettingsPathText } from '../components/SettingsPathText'
import { bookSearch } from '../coverDecision'
import { useFileCensus } from '../fileCensus'
import {
  ebookEncryptedGuidance,
  excludedGuidance,
  excludedLabels,
  fileHealthLabels,
  isFileHealthKind,
} from '../labels'
import { useLibraryName, useSettingsRead } from '../libraryNames'
import { librarySearchIdentity } from '../libraryPreparation'
import { useLibrarySearchNavigation } from '../librarySearchNavigation'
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

// The browser address is optional. A catalogue id belongs in the encoded
// link only. Empty and dot segments cannot name an item on a browser path.
function LocateBook({ work }: { work: FileHealthWork }) {
  const { http } = useReviewContext()
  const { item } = work.address
  const supported = item.trim() !== '' && item !== '.' && item !== '..'
  // Until Settings is read, whether an address is missing is not known.
  const settingsRead = useSettingsRead(http, supported).data !== undefined
  const page = useAudiobookshelfPage(supported ? work.address : undefined)
  const unreadable = work.excluded?.reason === 'title_unreadable'
  const term = unreadable || work.title === 'Preparation unavailable' ? work.authors[0] : work.title
  const format = work.excluded?.format?.toUpperCase()
  return (
    <div className="file-health-locate">
      {page ? (
        <>
          <AudiobookshelfLink page={page} className="button-primary" />
          <span>Opens this item in a new tab.</span>
        </>
      ) : (
        <>
          <p>
            In Audiobookshelf, open <bdi>{work.libraryName}</bdi>.{' '}
            {term ? (
              <>
                Search for “<bdi>{term}</bdi>”.{' '}
              </>
            ) : null}
            {unreadable ? 'Look for a work with a missing or unreadable title. ' : null}
            {format ? (
              <>
                Check for <bdi>{format}</bdi> files.
              </>
            ) : null}
          </p>
          {!supported ? (
            <p>No direct link is available for this item.</p>
          ) : settingsRead ? (
            <p>
              Check the Browser address in{' '}
              <Link to="/settings" search={{ group: 'connection' }}>
                Settings
              </Link>{' '}
              to open this item directly.
            </p>
          ) : null}
        </>
      )}
    </div>
  )
}

function Work({ work }: { work: FileHealthWork }) {
  const { preparation, excluded } = work
  const [locating, setLocating] = useState(false)
  return (
    <li>
      <div className="file-health-identity">
        <div>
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
        </div>
        <button
          type="button"
          className="work-action"
          aria-expanded={locating}
          aria-label={`${locating ? 'Close' : 'Locate book'}, ${work.title}`}
          onClick={() => setLocating(!locating)}
        >
          {locating ? 'Close' : 'Locate book'}
        </button>
      </div>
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
      {locating ? <LocateBook work={work} /> : null}
    </li>
  )
}

// The finding list and the phone picker share the same selection and counts.
function Filters({
  shown,
  search,
  libraries,
  navigation,
  onChange,
  onClear,
}: {
  shown: FileHealthData
  search: LibrarySearch
  libraries: PreparationView['libraries'] | undefined
  navigation: ReturnType<typeof useLibrarySearchNavigation>
  onChange: (kind: FileHealthKind | undefined, library: string | undefined) => void
  onClear: () => void
}) {
  const { http } = useReviewContext()
  const libraryName = useLibraryName(http, (libraries?.length ?? 0) > 1).name
  const { kind, q, library } = search
  const id = useId()
  const input = useRef<HTMLInputElement>(null)
  const { queryText, runSearch, submitSearch } = navigation
  const choose = (next: FileHealthKind | undefined) => {
    if (next !== kind) onChange(next, library)
  }
  const kinds = [
    ...shown.counts,
    ...(kind && !shown.counts.some((count) => count.kind === kind) ? [{ kind, works: 0 }] : []),
  ]
  const libraryOptions = (libraries ?? []).map((item) => ({
    value: item.library,
    label: libraryName(item.library),
  }))
  if (library && !libraryOptions.some((option) => option.value === library)) {
    libraryOptions.push({ value: library, label: libraryName(library) })
  }
  const kindRow = (value: FileHealthKind | undefined, count: number) => (
    <li key={value ?? ''} className={value === kind ? 'is-current' : undefined}>
      <button type="button" aria-pressed={value === kind} onClick={() => choose(value)}>
        <span className="file-health-kind">{value ? fileHealthLabels[value] : copy.all}</span>{' '}
        <span className="names-row-works">{workCount(count)}</span>
      </button>
    </li>
  )
  return (
    <>
      <ListSearch
        id={`${id}-search`}
        label="Search file health"
        placeholder="Title, author or library"
        value={queryText}
        onChange={runSearch}
        onSubmit={submitSearch}
        inputRef={input}
      />
      <div className="file-health-filters">
        <div className="file-health-picker">
          <Dropdown
            compact
            ariaLabel="Finding"
            value={kind ?? ''}
            options={[
              { value: '', label: `All findings (${String(shown.works)})` },
              ...kinds.map((count) => ({
                value: count.kind,
                label: `${fileHealthLabels[count.kind]} (${String(count.works)})`,
              })),
            ]}
            onChange={(value) => choose(isFileHealthKind(value) ? value : undefined)}
          />
        </div>
        {libraryOptions.length > 1 || library ? (
          <Dropdown
            compact
            ariaLabel="Library"
            value={library ?? ''}
            options={[{ value: '', label: 'All libraries' }, ...libraryOptions]}
            onChange={(value) => {
              if (value === (library ?? '')) return
              onChange(kind, value || undefined)
            }}
          />
        ) : null}
      </div>
      {q || kind || library ? (
        <button
          className="work-action"
          type="button"
          onClick={() => {
            onClear()
            input.current?.focus()
          }}
        >
          Clear filters
        </button>
      ) : null}
      <ul className="names-list file-health-kinds" aria-label={copy.kinds}>
        {kindRow(undefined, shown.works)}
        {kinds.map((count) => kindRow(count.kind, count.works))}
      </ul>
    </>
  )
}

export default function FileHealthView() {
  const search = libraryRoute.useSearch()
  const navigate = useNavigate({ from: '/library' })
  const { http } = useReviewContext()
  const libraries = usePreparation().data?.libraries
  const noLibraryConnected = libraries?.length === 0
  const id = useId()
  const { kind, page = 1, q, library } = search
  const preserveScroll = useRef(true)
  const navigation = useLibrarySearchNavigation({
    urlQuery: q ?? '',
    searchIdentity: librarySearchIdentity(search),
    navigate,
    revealWorkspace: preserveScroll,
  })
  // The page on screen stays while another kind or page reads, under the kind
  // it was read for.
  const read = useRetainedQuery({
    queryKey: ['file-health', kind ?? '', page, q ?? '', library ?? ''] as const,
    queryFn: async (context) => ({
      kind,
      page,
      q,
      library,
      ...(await http.getFileHealth(kind, page, search, context.signal, queryWorkClass(context))),
    }),
    retry: false,
  })
  const census = useFileCensus(http)
  const files = useRef<HTMLHeadingElement>(null)
  const go = (next: {
    kind?: FileHealthKind | undefined
    page?: number
    library?: string | undefined
    q?: string
  }) =>
    navigate({
      search: {
        lens: search.lens,
        view: 'file_health',
        ...(next.kind ? { kind: next.kind } : {}),
        ...(next.q ? { q: next.q } : {}),
        ...(next.library ? { library: next.library } : {}),
        ...(next.page && next.page > 1 ? { page: next.page } : {}),
      },
      resetScroll: false,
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
  }, [kind, library, page, settled])
  const turn = (to: number) => {
    moving.current = true
    void go({ kind, page: to, library, q: q ?? '' })
  }
  const choose = (next: FileHealthKind | undefined, selected: string | undefined) => {
    moving.current = isPhone()
    void go({ kind: next, library: selected, q: navigation.queryText.trim() })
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
          ...(q ? { q } : {}),
          ...(library ? { library } : {}),
          ...(pages > 1 ? { page: pages } : {}),
        }}
        replace
      />
    )
  const empty = shown.works === 0
  const busy = read.isPlaceholderData || navigation.searchPending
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
            <Filters
              shown={shown}
              search={search}
              libraries={libraries}
              navigation={navigation}
              onChange={choose}
              onClear={() => void go({})}
            />
          )}
        </section>
        {empty ? null : (
          <section
            className="workspace-detail file-health-works"
            aria-labelledby={`${id}-works`}
            aria-busy={busy || undefined}
          >
            <h2 id={`${id}-works`} ref={works} tabIndex={-1}>
              {shown.kind ? fileHealthLabels[shown.kind] : copy.all}
            </h2>
            <p className="file-health-results" role="status">
              {workCount(shown.total)}
            </p>
            {shown.items.length ? (
              <ol>
                {shown.items.map((work) => (
                  <Work key={work.key} work={work} />
                ))}
              </ol>
            ) : (
              <p className="covers-empty">
                {shown.q || shown.library
                  ? 'No matching works. Try another search or clear the filters.'
                  : copy.gone}
              </p>
            )}
            {pages > 1 ? (
              <ListPager
                page={shown.page}
                previous={shown.page > 1 ? { go: () => turn(shown.page - 1) } : undefined}
                next={shown.page < pages ? { go: () => turn(shown.page + 1) } : undefined}
                busy={busy}
              />
            ) : null}
          </section>
        )}
      </div>
      <FilesOnDisk census={census} heading={files} />
    </div>
  )
}
