// The header of the Library's selected work: its cover, title and credits, how
// many of its fields need the owner or were decided automatically, and its
// work actions: Evidence, Find this book or its link, and More, which holds
// History (#1477, L1) and the work's page in Audiobookshelf (#2876). Moved out
// of the Library route under the route-size rule (#1903).
import { Link } from '@tanstack/react-router'
import { Children, useEffect, useId, useLayoutEffect, useRef, useState } from 'react'
import type { ReactNode } from 'react'

import type { LibraryCoverView, LibrarySearch, MediaKind, WorkAddress } from '../api/http'
import { BookMark } from '../components/BookMark'
import { useAudiobookshelfPage } from '../audiobookshelfPage'
import { AudiobookshelfLink } from '../components/AudiobookshelfLink'
import type { ReviewField } from '../fieldDecision'
import { menuShift, WORK_ACTIONS } from '../findThisBook'
import { mediaKindLabels } from '../labels'
import { normalizeDetailSearch } from '../router'
import { FindThisBookEntry } from './FindThisBook'
import type { FindEntryRow } from './FindThisBook'

// A disclosure whose list lies over what is below it, so opening it moves
// nothing. Escape and a press outside close it and give focus back to More.
function MoreMenu({ children }: { children: ReactNode }) {
  const [open, setOpen] = useState(false)
  const wrap = useRef<HTMLDivElement>(null)
  const button = useRef<HTMLButtonElement>(null)
  const menu = useRef<HTMLUListElement>(null)
  const list = useId()
  // The list opens from More's own edge. More can sit anywhere along a wrapped
  // row of actions, so the list is moved back where it would leave the screen
  // or the header, whose workspace cuts off what lies outside it.
  useLayoutEffect(() => {
    const shown = menu.current
    if (!open || !shown) return
    const place = (event?: Event) => {
      shown.style.translate = ''
      const box = shown.getBoundingClientRect()
      if (box.width === 0) return
      const root = document.documentElement
      const gap = parseFloat(getComputedStyle(root).fontSize)
      const header = shown.closest('.selected-work-header')?.getBoundingClientRect()
      const shift = menuShift(
        box.left,
        box.right,
        Math.max(gap, header?.left ?? 0),
        Math.min(root.clientWidth - gap, header?.right ?? Infinity),
      )
      const trigger = button.current?.getBoundingClientRect()
      const masthead = document.querySelector<HTMLElement>('.masthead')
      const clearance =
        masthead && getComputedStyle(masthead).position === 'sticky'
          ? masthead.getBoundingClientRect().bottom
          : 0
      const above = trigger ? trigger.top - gap / 4 - box.height : -Infinity
      const lift =
        box.bottom > root.clientHeight && above >= Math.max(gap, header?.top ?? 0, clearance)
          ? above - box.top
          : 0
      if (shift !== 0 || lift !== 0) shown.style.translate = `${String(shift)}px ${String(lift)}px`
      if (box.top + lift < clearance || box.bottom + lift > root.clientHeight) {
        if (event?.type === 'scroll') {
          if (shown.contains(document.activeElement)) button.current?.focus({ preventScroll: true })
          setOpen(false)
        } else {
          shown.scrollIntoView({ block: 'nearest' })
        }
      }
    }
    place()
    window.addEventListener('resize', place)
    // A scroll can change which side fits or put the list behind the masthead.
    window.addEventListener('scroll', place, true)
    return () => {
      window.removeEventListener('resize', place)
      window.removeEventListener('scroll', place, true)
      shown.style.translate = ''
    }
  }, [open])
  useEffect(() => {
    if (!open) return
    const outside = (event: PointerEvent) => {
      if (event.target instanceof Node && wrap.current?.contains(event.target)) return
      setOpen(false)
      button.current?.focus({ preventScroll: true })
    }
    const escape = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return
      event.preventDefault()
      setOpen(false)
      button.current?.focus()
    }
    document.addEventListener('pointerdown', outside)
    document.addEventListener('keydown', escape)
    return () => {
      document.removeEventListener('pointerdown', outside)
      document.removeEventListener('keydown', escape)
    }
  }, [open])
  return (
    <div
      className="work-more"
      ref={wrap}
      onBlur={(event) => {
        if (!wrap.current?.contains(event.relatedTarget)) setOpen(false)
      }}
    >
      <button
        ref={button}
        type="button"
        className="work-action"
        aria-label="More for this work"
        aria-expanded={open}
        aria-controls={list}
        onClick={() => setOpen(!open)}
      >
        More
      </button>
      <ul id={list} ref={menu} className="work-more-list" hidden={!open}>
        {Children.toArray(children).map((choice, index) => (
          <li
            key={index}
            onClick={(event) => {
              // A choice in the list closes it. One that opens a new tab
              // leaves this page as it was, so More takes the focus back.
              const chosen =
                event.target instanceof Element ? event.target.closest('a, button') : null
              if (!chosen) return
              if (chosen.getAttribute('target') === '_blank') button.current?.focus()
              setOpen(false)
            }}
          >
            {choice}
          </li>
        ))}
      </ul>
    </div>
  )
}

export function SelectedWorkHeader({
  search,
  identity,
  cover,
  reviewCaseId,
  fields,
  needsYou,
  countsHeld = false,
  selectedDestination,
  address,
  row,
}: {
  search: LibrarySearch
  identity: {
    title: string
    authors: readonly string[]
    library: string
    libraryDisplayName?: string
    mediaKind: MediaKind
  }
  cover: LibraryCoverView | undefined
  reviewCaseId: string
  /** Every field of the case, for the Automatic count. */
  fields: readonly ReviewField[]
  /** How many of its fields need the owner. */
  needsYou: number
  /** The counts are of options the page is not showing, so only their place stays (#2219). */
  countsHeld?: boolean
  selectedDestination: string | undefined
  /** The catalogue address the work's book link belongs to. */
  address: WorkAddress
  /** The work's Library row, which says whether Find this book or its pill shows. */
  row: FindEntryRow | undefined
}) {
  const page = useAudiobookshelfPage(address)
  const detail = (subview: 'evidence' | 'history') =>
    normalizeDetailSearch({ ...search, subview, field: selectedDestination })
  const actions = {
    evidence: (
      <Link
        key="evidence"
        params={{ reviewCaseId }}
        search={detail('evidence')}
        to="/review/$reviewCaseId"
      >
        Evidence
      </Link>
    ),
    find: <FindThisBookEntry key="find" address={address} row={row} work={identity} />,
    more: (
      <MoreMenu key="more">
        <Link params={{ reviewCaseId }} search={detail('history')} to="/review/$reviewCaseId">
          History
        </Link>
        {page ? <AudiobookshelfLink page={page} /> : null}
      </MoreMenu>
    ),
  }
  return (
    <header
      className="selected-work-header"
      tabIndex={-1}
      {...(search.preview && (search.attention !== 'open' || search.attentionDetail === 'open')
        ? { 'data-route-focus': 'true' }
        : {})}
    >
      <BookMark title={identity.title} cover={cover} />
      <div>
        <h2>
          <bdi>{identity.title}</bdi>
        </h2>
        <p>
          <bdi>
            {identity.authors.length ? identity.authors.join(', ') : 'Author details unavailable'}
          </bdi>{' '}
          · {identity.libraryDisplayName ?? identity.library} ·{' '}
          {mediaKindLabels[identity.mediaKind]}
        </p>
      </div>
      <dl className="selected-work-status" aria-hidden={countsHeld || undefined}>
        <div>
          <dt>Needs you</dt>
          <dd>{String(needsYou)}</dd>
        </div>
        <div>
          <dt>Automatic</dt>
          <dd>
            {String(
              fields.filter(
                (field) =>
                  field.humanDecision === null &&
                  field.automaticDecision !== null &&
                  !field.manualHold,
              ).length,
            )}
          </dd>
        </div>
      </dl>
      <nav className="selected-work-diagnostics" aria-label="Work actions">
        {WORK_ACTIONS.map((action) => actions[action])}
      </nav>
    </header>
  )
}
