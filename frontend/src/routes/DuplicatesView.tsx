import { Isolates } from '../components/Isolates'
import { Link, useBlocker, useNavigate } from '@tanstack/react-router'
import { useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react'

import type { DuplicateGroup, DuplicatesMatch, DuplicatesView as DuplicatesRead } from '../api/http'
import { Dropdown } from '../components/Dropdown'
import { LibraryViewSwitch } from '../components/LibraryViewSwitch'
import { ListSearch } from '../components/ListControls'
import {
  byAuthors,
  copiesIn,
  count,
  formatLabel,
  linksIn,
  members,
  pageOf,
  searchFold,
  tierLabel,
} from '../duplicates'
import { isolated, workIdentityLabels } from '../labels'
import { queryWorkClass, useRetainedQuery } from '../queryWork'
import { librarySearchIdentity } from '../libraryPreparation'
import { useLibrarySearchNavigation } from '../librarySearchNavigation'
import { routeFailureCopy } from '../routeFailure'
import { libraryRoute, usePreparation, useReviewContext } from '../router'
import { DuplicatesCompare, type Choice, type Keeps, type Picked } from './DuplicatesCompare'

// Library's Duplicates view (#1342): every work held more than once, read only.
// The owner moves the copies he does not want out of the library folder; this
// view never writes. Per-tier counts are counted from the groups shown.

const defaultMatch: DuplicatesMatch = 'title_and_creator'
const tiers = ['same_file', 'same_edition', 'same_work'] as const
// A link is one stored file with a copy: never an extra copy, and named apart
// only when there are any (#1344).
const extra = (groups: readonly DuplicateGroup[]) => groups.reduce((n, g) => n + copiesIn(g) - 1, 0)
const links = (groups: readonly DuplicateGroup[]) => groups.reduce((n, g) => n + linksIn(g), 0)
// "2 extra copies and 1 link", or "2 links" alone: never "0 extra copies".
const extraAndLinks = (groups: readonly DuplicateGroup[], and: string) => {
  const extras = extra(groups)
  const linked = links(groups)
  return [
    extras || !linked ? count(extras, 'extra copy', 'extra copies') : null,
    linked ? count(linked, 'link', 'links') : null,
  ]
    .filter((part) => part !== null)
    .join(and)
}
const andList = (items: readonly string[]) =>
  items.length < 2 ? items.join('') : `${items.slice(0, -1).join(', ')} and ${items.at(-1) ?? ''}`
const copy = {
  summary: (groups: readonly DuplicateGroup[]) =>
    `${groups.length === 1 ? '1 work is' : `${String(groups.length)} works are`} held more than once, with ${extraAndLinks(groups, ' and ')}. Move the copies you do not want out of the library folder, then rescan the library in Audiobookshelf.`,
  tier: (groups: readonly DuplicateGroup[]) =>
    `${count(groups.length, 'work', 'works')}, ${extraAndLinks(groups, ', ')}`,
  // N2, pending the owner's approval: the items whose folder is not seen.
  leftOut: (n: number) =>
    n === 1
      ? '1 Audiobookshelf item is not compared because Mechanical Librarian can’t see its folder.'
      : `${n.toLocaleString('en-US')} Audiobookshelf items are not compared because Mechanical Librarian can’t see their folders.`,
  // N6, pending the owner's approval.
  empty: 'No work is held more than once.',
  emptySoFar: 'No work is held more than once in the files compared so far.',
  notFinished:
    'Mechanical Librarian has not finished comparing the files in the library folders. Copies it has not compared yet are not listed.',
  unread: (n: number) =>
    n === 1
      ? '1 file could not be read, so it is not compared.'
      : `${n.toLocaleString('en-US')} files could not be read, so they are not compared.`,
  noMainFile: (n: number) =>
    n === 1
      ? '1 Audiobookshelf item holds several books and none is its main file, so it is not compared.'
      : `${n.toLocaleString('en-US')} Audiobookshelf items hold several books and none is their main file, so they are not compared.`,
  // N8, pending the owner's approval.
  loading: 'Loading duplicates…',
  // N9, pending the owner's approval: the label; the options are Book matching's.
  match: 'Match',
  heading: 'Duplicates',
  count: (groups: readonly DuplicateGroup[]) =>
    `${count(groups.length, 'work', 'works')} · ${extraAndLinks(groups, ' · ')}`,
  searchLabel: 'Search title or author',
  searchPlaceholder: 'Search duplicates…',
  pairs: 'Ebook and audiobook pairs',
  pairsNote: 'These are kept apart from the copies above.',
  resolved: (titles: readonly string[]) =>
    titles.length === 1
      ? `Resolved since the last scan: ${titles[0] ?? ''} now has one copy.`
      : // N5, pending the owner's approval.
        `Resolved since the last scan: ${andList(titles)} now have one copy each.`,
}

function Summary({ groups }: { groups: readonly DuplicateGroup[] }) {
  return (
    <>
      <p>{copy.summary(groups)}</p>
      <ul className="dup-tier-counts">
        {tiers.map((tier) => {
          const inTier = groups.filter((g) => g.tier === tier)
          // A tier with no works is not listed (D2).
          return inTier.length ? (
            <li key={tier}>
              <span className="dup-tier" data-tier={tier}>
                {tierLabel[tier]}
              </span>{' '}
              {copy.tier(inTier)}
            </li>
          ) : null
        })}
      </ul>
    </>
  )
}

const unfinished = (read: DuplicatesRead) =>
  read.comparison === 'in_progress' || read.comparison === 'not_started'

function Coverage({ read }: { read: DuplicatesRead }) {
  if (!(unfinished(read) || read.left_out || read.no_main_file || read.unread_files)) return null
  return (
    <div className="dup-coverage">
      <strong>{unfinished(read) ? 'Comparison incomplete' : 'Left out of the comparison'}</strong>
      {read.left_out ? (
        <span>
          {read.left_out.toLocaleString('en-US')} {read.left_out === 1 ? 'item is' : 'items are'} in
          folders Mechanical Librarian can’t see.
        </span>
      ) : null}
      {read.no_main_file ? (
        <span>
          {read.no_main_file.toLocaleString('en-US')}{' '}
          {read.no_main_file === 1 ? 'item has' : 'items have'} no main file.
        </span>
      ) : null}
      {read.unread_files ? (
        <span>
          {read.unread_files.toLocaleString('en-US')} {read.unread_files === 1 ? 'file' : 'files'}{' '}
          could not be read.
        </span>
      ) : null}
      <button
        type="button"
        aria-controls="dup-details"
        onClick={() => {
          const details = document.getElementById('dup-details')
          details?.focus({ preventScroll: true })
          details?.scrollIntoView({ block: 'start' })
        }}
      >
        View details
      </button>
    </div>
  )
}

// Group, search, page and Match changes all stay in this view. Only leaving
// it discards the owner's selection and the copies they chose to keep.
function LeaveDuplicates({ changed }: { changed: boolean }) {
  const blocker = useBlocker({
    disabled: !changed,
    withResolver: true,
    shouldBlockFn: ({ next }) => next.routeId !== '/library' || next.search.view !== 'duplicates',
  })
  const dialog = useRef<HTMLDialogElement>(null)
  useLayoutEffect(() => {
    const element = dialog.current
    if (!element || blocker.status !== 'blocked') return
    const trigger = document.activeElement
    element.showModal()
    element.querySelector('button')?.focus()
    return () => {
      element.close()
      if (trigger instanceof HTMLElement) trigger.focus({ preventScroll: true })
    }
  }, [blocker.status])
  if (blocker.status !== 'blocked') return null
  return (
    <dialog
      ref={dialog}
      className="dup-leave"
      aria-labelledby="dup-leave-title"
      aria-describedby="dup-leave-body"
      onCancel={(event) => {
        event.preventDefault()
        blocker.reset()
      }}
    >
      <h2 id="dup-leave-title">Leave Duplicates?</h2>
      <p id="dup-leave-body">
        You’ll lose your selections and Keep choices. Your files will stay where they are.
      </p>
      <div className="actions">
        <button type="button" className="button-primary" onClick={blocker.reset}>
          Stay in Duplicates
        </button>
        <button type="button" onClick={blocker.proceed}>
          Leave and clear choices
        </button>
      </div>
    </dialog>
  )
}

// The notes on what the copies above leave out: a comparison not finished,
// pairs, the items and files not compared, and the works resolved since the
// last scan.
function Others({ read }: { read: DuplicatesRead }) {
  return (
    <div
      className="dup-others"
      role="group"
      aria-label="Comparison details"
      id="dup-details"
      tabIndex={-1}
    >
      {unfinished(read) ? <p className="dup-not-finished">{copy.notFinished}</p> : null}
      {read.pairs.length ? (
        <section aria-labelledby="dup-pairs">
          <h2 id="dup-pairs">{copy.pairs}</h2>
          <p>{copy.pairsNote}</p>
          <ul>
            {read.pairs.map((pair, i) => (
              <li key={`${pair.title}-${String(i)}`}>
                <strong>
                  <bdi>{pair.title}</bdi>
                </strong>{' '}
                by <bdi>{byAuthors(pair.authors)}</bdi>: {andList(pair.formats.map(formatLabel))}
              </li>
            ))}
          </ul>
        </section>
      ) : null}
      {read.left_out ? <p className="dup-left-out">{copy.leftOut(read.left_out)}</p> : null}
      {read.no_main_file ? (
        <p className="dup-no-main-file">{copy.noMainFile(read.no_main_file)}</p>
      ) : null}
      {read.unread_files ? <p className="dup-unread">{copy.unread(read.unread_files)}</p> : null}
      {read.resolved.length ? (
        <p className="dup-resolved">
          <Isolates text={copy.resolved(read.resolved.map((work) => isolated(work.title)))} />
        </p>
      ) : null}
    </div>
  )
}

const phoneQuery = '(max-width: 760px)'
const subscribePhone = (change: () => void) => {
  if (typeof window.matchMedia !== 'function') return () => undefined
  const media = window.matchMedia(phoneQuery)
  media.addEventListener('change', change)
  return () => media.removeEventListener('change', change)
}
const isPhone = () =>
  typeof window.matchMedia === 'function' && window.matchMedia(phoneQuery).matches

/** Whether a group's title or authors, or a member's, hold every word of
 * the search: works of one file can differ in both (#1344). */
const matches = (group: DuplicateGroup, q: string) => {
  const text = searchFold(
    [
      group.title,
      ...group.authors,
      ...group.members.flatMap((m) => [m.title ?? '', ...m.authors]),
    ].join(' '),
  )
  return searchFold(q)
    .split(/\s+/)
    .every((word) => text.includes(word))
}

function useDuplicateChoices(result: DuplicatesRead | undefined) {
  const [keeps, setKeeps] = useState<Keeps>({})
  const [picked, setPicked] = useState<Picked>({})
  // Only a fresh result for the level where a choice was made can retire it.
  // Search and paging hide groups, as can the 5,000-group response limit.
  const changed = Object.keys(keeps).length > 0 || Object.keys(picked).length > 0
  const [previous, setPrevious] = useState(result)
  if (result && result !== previous) {
    setPrevious(result)
    if (changed) {
      const byKey = new Map(result.groups.map((g) => [g.key, g]))
      const current = ([key, choice]: [string, Choice]) => {
        if (choice.match !== result.match) return true
        const group = byKey.get(key)
        if (!group) return result.groups.length === 5000
        if (choice.of !== members(group)) return false
        if ('keep' in choice) return choice.keep !== group.recommended
        return group.recommended !== null || keeps[key]?.of === choice.of
      }
      setKeeps(Object.fromEntries(Object.entries(keeps).filter(current)))
      setPicked(Object.fromEntries(Object.entries(picked).filter(current)))
    }
  }
  return { keeps, setKeeps, picked, setPicked, changed }
}

export default function DuplicatesView() {
  const search = libraryRoute.useSearch()
  const navigate = useNavigate({ from: '/library' })
  const { http } = useReviewContext()
  const match = search.match ?? defaultMatch
  const noLibraryConnected = usePreparation().data?.libraries.length === 0
  // The last level's groups stay on screen while another level reads, so
  // the comparison, its Keep choices and the selection are never torn down.
  const read = useRetainedQuery({
    queryKey: ['duplicates', match] as const,
    queryFn: (context) => http.getDuplicates(match, context.signal, queryWorkClass(context)),
    retry: false,
  })
  const { keeps, setKeeps, picked, setPicked, changed } = useDuplicateChoices(
    read.isSuccess && !read.isPlaceholderData ? read.data : undefined,
  )
  const phone = useSyncExternalStore(subscribePhone, isPhone, () => false)
  // The search box works as Works' does: each keystroke filters at once and
  // the address follows, so Back and a shared link keep the search (#2194).
  const searchInput = useRef<HTMLInputElement>(null)
  const revealWorkspace = useRef(false)
  const { queryText, runSearch, submitSearch } = useLibrarySearchNavigation({
    urlQuery: search.q ?? '',
    searchIdentity: librarySearchIdentity(search),
    navigate,
    revealWorkspace,
  })
  const q = queryText.trim()
  const all = read.data?.groups ?? []
  const groups = q ? all.filter((g) => matches(g, q)) : all
  const open = groups.some((g) => g.key === search.group) ? search.group : undefined
  // An address naming a group but no page opens the page that lists it.
  const page = search.page ?? (open === undefined ? 1 : pageOf(groups, open))
  const go = (group: string | undefined, replace: boolean) =>
    void navigate({
      search: (current) => {
        // The box's text, as Match keeps it: a search the address has not
        // caught up with yet stays with the group opened.
        const next = { ...current }
        if (q) next.q = q
        else delete next.q
        if (group !== undefined) next.group = group
        else {
          delete next.group
          // Leaving a group keeps the page that listed it, even when the
          // address named only the group.
          if (page > 1) next.page = page
        }
        return next
      },
      replace,
    })
  const heading = (
    <header className="library-header">
      <LeaveDuplicates changed={changed} />
      <div className="library-title">
        <h1 data-route-focus tabIndex={-1}>
          Library
        </h1>
        <LibraryViewSwitch view="duplicates" />
      </div>
    </header>
  )
  if (noLibraryConnected)
    return (
      <div className="library-page variant-m-workspace dup-page">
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
  // Another level is reading while the last one's groups stay on screen.
  const switching = read.isPlaceholderData
  const compactDetail = phone && open !== undefined
  const notice = all.length ? (
    <p className="dup-transient">
      Your selections and Keep choices last only while Duplicates is open.
    </p>
  ) : null
  const head = (
    <>
      <div className="library-works-heading">
        <h2 id="dup-side-title">{copy.heading}</h2>
        <span>{copy.count(all)}</span>
      </div>
      {read.data ? <Coverage read={read.data} /> : null}
      <div className="dup-match">
        <span aria-hidden="true">{copy.match}</span>
        <Dropdown
          ariaLabel={copy.match}
          compact
          value={match}
          options={[
            {
              value: 'title_and_creator_exact',
              label: workIdentityLabels.title_and_creator_exact,
            },
            { value: 'title_and_creator', label: workIdentityLabels.title_and_creator },
          ]}
          onChange={(next) =>
            void navigate({
              search: {
                lens: search.lens,
                view: 'duplicates',
                ...(next === defaultMatch ? {} : { match: next as DuplicatesMatch }),
                // The box's text, not the address's: a keystroke the address
                // has not caught up with yet stays in the search.
                ...(q ? { q } : {}),
              },
            })
          }
        />
        {/* The status shares the control's row, so loading adds no height. */}
        <span className="dup-match-status" role="status">
          {switching ? copy.loading : null}
        </span>
      </div>
      <ListSearch
        id="dup-query"
        label={copy.searchLabel}
        placeholder={copy.searchPlaceholder}
        value={queryText}
        onChange={runSearch}
        onSubmit={submitSearch}
        inputRef={searchInput}
      />
      {compactDetail ? null : notice}
    </>
  )
  const below = read.data ? (
    <div className="dup-below">
      {all.length ? (
        <div className="dup-summary-text">
          <Summary groups={all} />
        </div>
      ) : null}
      <Others read={read.data} />
    </div>
  ) : null
  return (
    <div className="library-page variant-m-workspace dup-page">
      {heading}
      {read.isPending ? (
        <p role="status">{copy.loading}</p>
      ) : read.isError ? (
        <div className="covers-failure" role="alert">
          <p>{routeFailureCopy(read.error).message}</p>
          <button type="button" onClick={() => void read.refetch()}>
            Reload
          </button>
        </div>
      ) : (
        <>
          {compactDetail ? notice : null}
          <DuplicatesCompare
            match={match}
            groups={groups}
            all={all}
            open={open}
            named={search.group}
            empty={unfinished(read.data) ? copy.emptySoFar : copy.empty}
            keeps={keeps}
            onKeeps={setKeeps}
            picked={picked}
            onPicked={setPicked}
            onOpen={(key) => go(key, !isPhone())}
            onBack={() => go(undefined, false)}
            head={head}
            page={page}
            onPage={(to) =>
              navigate({
                search: (current) => {
                  const next = { ...current }
                  if (q) next.q = q
                  else delete next.q
                  delete next.group
                  if (to > 1) next.page = to
                  else delete next.page
                  return next
                },
                // The list column scrolls itself to the new page's top.
                resetScroll: false,
              })
            }
            searching={q !== ''}
            onClearSearch={() => {
              runSearch('')
              searchInput.current?.focus()
            }}
            busy={switching}
            below={phone ? null : below}
          />
          {/* A phone shows the list or one group; the notes follow the list. */}
          {phone && open === undefined ? below : null}
        </>
      )}
    </div>
  )
}
