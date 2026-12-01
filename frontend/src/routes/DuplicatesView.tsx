import { Link, useNavigate } from '@tanstack/react-router'
import { useState, useSyncExternalStore } from 'react'
import type { ReactNode } from 'react'

import type { DuplicateGroup, DuplicatesMatch, DuplicatesView as DuplicatesRead } from '../api/http'
import { LibraryViewSwitch } from '../components/LibraryViewSwitch'
import { SegmentedControl } from '../components/SegmentedControl'
import { byAuthors, count, formatLabel, tierLabel } from '../duplicates'
import { workIdentityLabels } from '../labels'
import { queryWorkClass, useRetainedQuery } from '../queryWork'
import { routeFailureCopy } from '../routeFailure'
import { libraryRoute, usePreparation, useReviewContext } from '../router'
import { DuplicatesCompare, type Keeps, type Picked } from './DuplicatesCompare'

// Library's Duplicates view (#1342): every work held more than once, read only.
// The owner moves the copies he does not want out of the library folder; this
// view never writes. Per-tier counts are counted from the groups shown.

const defaultMatch: DuplicatesMatch = 'title_and_creator'
const tiers = ['same_file', 'same_edition', 'same_work'] as const
const extra = (groups: readonly DuplicateGroup[]) =>
  groups.reduce((n, g) => n + g.members.length - 1, 0)
const andList = (items: readonly string[]) =>
  items.length < 2 ? items.join('') : `${items.slice(0, -1).join(', ')} and ${items.at(-1) ?? ''}`
const copy = {
  summary: (works: number, copies: number) =>
    `${works === 1 ? '1 work is' : `${String(works)} works are`} held more than once, with ${count(copies, 'extra copy', 'extra copies')}. Move the copies you do not want out of the library folder, then rescan the library in Audiobookshelf.`,
  tier: (works: number, copies: number) =>
    `${count(works, 'work', 'works')}, ${count(copies, 'extra copy', 'extra copies')}`,
  // N2, pending the owner's approval: the items whose folder is not seen.
  leftOut: (n: number) =>
    n === 1
      ? '1 Audiobookshelf item is not compared because Mechanical Librarian can’t see its folder.'
      : `${n.toLocaleString('en-US')} Audiobookshelf items are not compared because Mechanical Librarian can’t see their folders.`,
  // N3, pending the owner's approval; shown until #1344.
  notListed:
    'Extra files inside one Audiobookshelf item, and files Audiobookshelf has not added, are not listed yet.',
  // N6, pending the owner's approval.
  empty: 'No work is held more than once.',
  // N8, pending the owner's approval.
  loading: 'Loading duplicates…',
  // N9, pending the owner's approval: the label; the options are Book matching's.
  match: 'Match',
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
      <p>{copy.summary(groups.length, extra(groups))}</p>
      <ul className="dup-tier-counts">
        {tiers.map((tier) => {
          const inTier = groups.filter((g) => g.tier === tier)
          // A tier with no works is not listed (D2).
          return inTier.length ? (
            <li key={tier}>
              <span className="dup-tier" data-tier={tier}>
                {tierLabel[tier]}
              </span>{' '}
              {copy.tier(inTier.length, extra(inTier))}
            </li>
          ) : null
        })}
      </ul>
    </>
  )
}

// The notes on what the copies above leave out: pairs, the files not listed
// yet, the items not compared, and the works resolved since the last scan.
// On a phone the Match control sits here too, below the list.
function Others({ read, match }: { read: DuplicatesRead; match?: ReactNode }) {
  return (
    <div className="dup-others">
      {match}
      {read.pairs.length ? (
        <section aria-labelledby="dup-pairs">
          <h2 id="dup-pairs">{copy.pairs}</h2>
          <p>{copy.pairsNote}</p>
          <ul>
            {read.pairs.map((pair, i) => (
              <li key={`${pair.title}-${String(i)}`}>
                <strong>{pair.title}</strong> by {byAuthors(pair.authors)}:{' '}
                {andList(pair.formats.map(formatLabel))}
              </li>
            ))}
          </ul>
        </section>
      ) : null}
      <p>{copy.notListed}</p>
      {read.left_out ? <p className="dup-left-out">{copy.leftOut(read.left_out)}</p> : null}
      {read.resolved.length ? (
        <p className="dup-resolved">{copy.resolved(read.resolved.map((work) => work.title))}</p>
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
  // Keep choices and the selection, per group key and its copies, held here
  // so they outlast a Match switch: the same copies make the same key.
  const [keeps, setKeeps] = useState<Keeps>({})
  const [picked, setPicked] = useState<Picked>({})
  const phone = useSyncExternalStore(subscribePhone, isPhone, () => false)
  const groups = read.data?.groups ?? []
  const open = groups.some((g) => g.key === search.group) ? search.group : undefined
  const go = (group: string | undefined, replace: boolean) =>
    void navigate({
      search: {
        lens: search.lens,
        view: 'duplicates',
        ...(search.match ? { match: search.match } : {}),
        ...(group === undefined ? {} : { group }),
      },
      replace,
    })
  const heading = (
    <header className="library-header">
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
      <div className="dup-page">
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
  const matchControl = (
    <div className="dup-match">
      {/* The status shares the label's row, so loading adds no height. */}
      <div className="dup-match-head">
        <span aria-hidden="true">{copy.match}</span>
        <span className="dup-match-status" role="status">
          {switching ? copy.loading : null}
        </span>
      </div>
      <SegmentedControl
        label={copy.match}
        value={match}
        busy={switching}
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
              ...(next === defaultMatch ? {} : { match: next }),
            },
          })
        }
      />
    </div>
  )
  // A phone showing one group shows only that group and the way back.
  const groupScreen = phone && open !== undefined
  return (
    <div className="dup-page">
      {heading}
      {groupScreen ? null : (
        // On a wide screen the Match control sits beside the summary, so it
        // adds no row; on a phone it waits below the list.
        <div className="dup-summary">
          <div className="dup-summary-text">
            {read.data && groups.length ? <Summary groups={groups} /> : null}
          </div>
          {phone ? null : matchControl}
        </div>
      )}
      {read.isPending ? (
        <p role="status">{copy.loading}</p>
      ) : read.isError ? (
        <div className="covers-failure" role="alert">
          <p>{routeFailureCopy(read.error).message}</p>
          <button type="button" onClick={() => void read.refetch()}>
            Reload
          </button>
        </div>
      ) : groups.length === 0 ? (
        <p className="covers-empty">{copy.empty}</p>
      ) : (
        <DuplicatesCompare
          groups={groups}
          open={open}
          keeps={keeps}
          onKeeps={setKeeps}
          picked={picked}
          onPicked={setPicked}
          onOpen={(key) => go(key, !isPhone())}
          onBack={() => go(undefined, false)}
        />
      )}
      {read.data && !groupScreen ? (
        <Others read={read.data} match={phone ? matchControl : undefined} />
      ) : null}
    </div>
  )
}
