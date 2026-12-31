import { useEffect, useRef } from 'react'
import type { RefObject, SubmitEventHandler } from 'react'
import type { InfiniteData, UseInfiniteQueryResult } from '@tanstack/react-query'

import { AttentionFilters } from './AttentionFilters'
import { BuildMismatchError } from '../api/http'
import type { AttentionItemView, AttentionView, LibrarySearch, ReviewHttp } from '../api/http'
import { type AttentionScope } from '../attentionQueue'
import { StaleBuildRead } from '../components/StaleBuildRead'
import { UpgradeNotice } from '../components/UpgradeNotice'
import { AskUntilTheLimit } from '../components/AskUntilTheLimit'
import {
  attentionWaiting,
  shownWaiting,
  suggestionsHeld,
  suggestionsWaitingLine,
  useReviewerSpending,
} from '../reviewerSpending'
import { focusAfterRetry } from '../focusAfterRetry'
import type { ReviewField } from '../fieldDecision'
import { askedAgainSentence } from '../fieldReasons'
import { Isolates } from '../components/Isolates'
import { destinationLabel, isolated, mediaKindLabels } from '../labels'
import { useReviewContext } from '../router'

/** An attention row, with the cursor of the page that listed it. */
export type AttentionQueueItem = AttentionItemView & { attentionCursor: string | undefined }

/**
 * Load more keeps its place: once the page lands, focus moves to the first row
 * it added, even when that row joins a work already in the rail (#1284). The
 * press ends at the query's next data or error update, whether or not a render
 * saw it fetching, so a refetch that cancels the page ends it too; a new search
 * drops it, and focus moves only for an added page the owner has not left.
 * A press from Try again (`retry`) that fails again hands focus to the control
 * that replaces it (`moreRetry`); a plain Load more failure leaves focus on Load
 * more.
 */
const useAttentionLoadMore = (
  search: LibrarySearch,
  attention: UseInfiniteQueryResult<InfiniteData<AttentionView>>,
  attentionItems: readonly AttentionQueueItem[],
  attentionRail: RefObject<HTMLElement | null>,
) => {
  // A load-more failure's Try again, or Reload once the tab is on an earlier build.
  const moreRetry = useRef<HTMLButtonElement>(null)
  const attentionKey = JSON.stringify([
    search.q,
    search.attentionLibrary,
    search.attentionField,
    search.attentionReason,
  ])
  const loadMore = useRef<{
    key: string
    pages: number
    updated: number
    errors: number
    from: number
    retry: boolean
    control: Element | null
  } | null>(null)
  useEffect(() => {
    const pending = loadMore.current
    if (!pending) return
    if (pending.key !== attentionKey || attention.errorUpdateCount > pending.errors) {
      loadMore.current = null
      if (pending.key === attentionKey && pending.retry)
        focusAfterRetry(
          () => moreRetry.current,
          () => attentionRail.current,
        )
      return
    }
    const pages = attention.data?.pages.length ?? 0
    if (attention.dataUpdatedAt === pending.updated && pages <= pending.pages) return
    loadMore.current = null
    if (pages <= pending.pages) return
    const active = document.activeElement
    if (active && active !== document.body && active !== pending.control) return
    const first = attentionItems[pending.from]
    const row = first
      ? [
          ...(attentionRail.current?.querySelectorAll<HTMLElement>('[data-attention-row]') ?? []),
        ].find((node) => node.dataset.attentionRow === `${first.id}:${first.destination}`)
      : undefined
    ;(row ?? attentionRail.current)?.focus()
  }, [
    attention.data,
    attentionItems,
    attentionKey,
    attentionRail,
    attention.dataUpdatedAt,
    attention.errorUpdateCount,
  ])
  const fetchMore = (retry: boolean) => {
    if (loadMore.current || attention.isFetchingNextPage) return
    loadMore.current = {
      key: attentionKey,
      pages: attention.data?.pages.length ?? 0,
      updated: attention.dataUpdatedAt,
      errors: attention.errorUpdateCount,
      from: attentionItems.length,
      retry,
      control: document.activeElement,
    }
    void attention.fetchNextPage()
  }
  return { moreRetry, fetchMore }
}

// One work's fields in the queue, under the work they belong to.
const AttentionWorkGroup = ({
  group,
  position,
  search,
  selected,
  placeholder,
  selectFromQueue,
}: {
  group: readonly AttentionQueueItem[]
  position: number
  search: LibrarySearch
  selected: Pick<ReviewField, 'destination'> | undefined
  /** The rows are the previous search's, shown busy until this one's read settles. */
  placeholder: boolean
  selectFromQueue: (
    reviewCaseId: string,
    field: string,
    attentionCursor: string | undefined,
  ) => void
}) => {
  const work = group[0]
  if (!work) return null
  return (
    <div className="attention-work-group">
      <div className="attention-work-identity">
        <span className="attention-position">{String(position)}</span>
        <span>
          <strong>
            <bdi>{work.title}</bdi>
          </strong>
          <small>
            <bdi>
              {work.authors.length ? work.authors.join(', ') : 'Author details unavailable'}
            </bdi>
          </small>
          <small>
            {work.libraryDisplayName ?? work.library} · {mediaKindLabels[work.mediaKind]}
          </small>
        </span>
        <span className="attention-work-count">
          {`${String(group.length)} ${group.length === 1 ? 'field' : 'fields'}`}
        </span>
      </div>
      <ul className="attention-field-rows">
        {group.map((item) => {
          const reason =
            askedAgainSentence(item.askedAgain) ??
            (item.classificationReason === 'This field needs your choice.'
              ? undefined
              : item.classificationReason?.replace(/\.$/u, ''))
          const line = `${destinationLabel(item.destination)}${reason ? ` · ${reason}` : ''}`
          return (
            <li key={item.destination}>
              <button
                className="attention-queue-item"
                // The same field in two works would otherwise share a name in a
                // screen reader's list of buttons; the work is shown above (#1361).
                aria-label={`${line}, ${work.title}`}
                aria-current={
                  item.id === search.preview && item.destination === selected?.destination
                }
                aria-disabled={placeholder || undefined}
                data-attention-row={`${item.id}:${item.destination}`}
                onClick={() => selectFromQueue(item.id, item.destination, item.attentionCursor)}
              >
                <span className="attention-queue-copy">
                  <b>{line}</b>
                </span>
              </button>
            </li>
          )
        })}
      </ul>
    </div>
  )
}

/**
 * The Attention queue beside Library's workspace. Library owns the attention
 * read, the selection and the rail's focus lifecycle, since its footer, the
 * selected work and the toolbar toggle read them too; the rail lists the queue,
 * loads more of it and recovers a failed read.
 */
export const AttentionRail = ({
  search,
  countText,
  loadedItems,
  queryText,
  runSearch,
  submitSearch,
  changeFilter,
  attention,
  attentionItems,
  attentionGroups,
  attentionRail,
  attentionHeading,
  selected,
  closeAttention,
  clearSearch,
  selectFromQueue,
  restartSentence,
}: {
  search: LibrarySearch
  /** The rail's count line, from the Library summary and the works read. */
  countText: string
  loadedItems: readonly AttentionQueueItem[]
  queryText: string
  runSearch: (value: string) => void
  submitSearch: SubmitEventHandler<HTMLFormElement>
  changeFilter: (key: keyof AttentionScope, value: string) => void
  attention: UseInfiniteQueryResult<InfiniteData<AttentionView>>
  attentionItems: readonly AttentionQueueItem[]
  attentionGroups: readonly (readonly AttentionQueueItem[])[]
  attentionRail: RefObject<HTMLElement | null>
  attentionHeading: RefObject<HTMLHeadingElement | null>
  selected: Pick<ReviewField, 'destination'> | undefined
  closeAttention: () => void
  /** Clears Library's search; the rail stays open and keeps focus on its heading. */
  clearSearch: () => void
  selectFromQueue: (
    reviewCaseId: string,
    field: string,
    attentionCursor: string | undefined,
  ) => void
  /**
   * The restart sentence, with its leading space, or empty when the Works
   * failure beside the rail already says it on the same screen (#1765).
   */
  restartSentence: string
}) => {
  const { http } = useReviewContext()
  const attentionRetry = useRef<HTMLButtonElement>(null)
  const loadMoreButton = useRef<HTMLButtonElement>(null)
  const { moreRetry, fetchMore } = useAttentionLoadMore(
    search,
    attention,
    attentionItems,
    attentionRail,
  )
  // Clear search keeps focus on the rail's heading. The cleared search is a
  // new route identity whose ready focus moves to Library's header a frame
  // later, so the heading takes it back once that has run, unless the owner
  // has moved on, before the clear landed or after (#2224).
  const headingAfterClear = useRef(false)
  useEffect(() => {
    if (!headingAfterClear.current) return
    headingAfterClear.current = false
    if (search.q) return
    // Focus is on the heading, or dropped to the page as the rail redrew; on
    // anything else the owner moved it before the clear landed.
    const held = document.activeElement
    if (held !== attentionHeading.current && held !== document.body) return
    let focusFrame = 0
    const routeFrame = requestAnimationFrame(() => {
      focusFrame = requestAnimationFrame(() => {
        const active = document.activeElement
        const routeTarget = document.querySelector('#main-content [data-route-focus]')
        if (active === document.body || active === routeTarget)
          attentionHeading.current?.focus({ preventScroll: true })
      })
    })
    return () => {
      cancelAnimationFrame(routeFrame)
      cancelAnimationFrame(focusFrame)
    }
  }, [search.q, attentionHeading])
  if (search.attention !== 'open') return null
  return (
    <aside
      className="attention-rail"
      aria-label="Attention queue"
      aria-busy={attention.isPlaceholderData || undefined}
      tabIndex={-1}
      ref={attentionRail}
      onKeyDown={(event) => {
        if (event.key === 'Escape') {
          event.preventDefault()
          closeAttention()
          return
        }
      }}
    >
      <header>
        <div>
          <h2 ref={attentionHeading} tabIndex={-1}>
            Attention
          </h2>
          <p>{countText}</p>
        </div>
        <button onClick={closeAttention}>All works</button>
      </header>
      <UpgradeNotice http={http} focusAfterDismiss={attentionHeading} brief />
      <SpendingWaitingLine http={http} heading={attentionHeading} />
      <AttentionFilters
        search={search}
        loadedItems={loadedItems}
        queryText={queryText}
        runSearch={runSearch}
        submitSearch={submitSearch}
        changeFilter={changeFilter}
        clearSearch={clearSearch}
      />
      {attention.hasNextPage ? (
        <p className="attention-more-reasons">
          More questions and reasons may appear as you load more.
        </p>
      ) : null}
      {attention.hasNextPage &&
      attention.isFetching &&
      (search.attentionLibrary || search.attentionField || search.attentionReason) ? (
        <p role="status">Loading matching questions…</p>
      ) : null}
      {attention.isRefetchError ? (
        attention.error instanceof BuildMismatchError ? (
          <StaleBuildRead lead="Attention was not refreshed." />
        ) : (
          <p role="alert">
            Attention could not be refreshed.{' '}
            <button
              type="button"
              onClick={() =>
                // A read that succeeds takes this button with it.
                void attention.refetch().then((result) => {
                  if (result.isSuccess)
                    focusAfterRetry(
                      () => attentionHeading.current,
                      () => attentionRail.current,
                    )
                })
              }
            >
              Try again
            </button>
          </p>
        )
      ) : null}
      {attention.data === undefined && attention.error instanceof BuildMismatchError ? (
        <StaleBuildRead lead="Attention was not loaded." ref={attentionRetry} />
      ) : attention.data === undefined ? (
        <p role={attention.isError ? 'alert' : 'status'}>
          {attention.isError ? (
            <>
              {`Attention could not be loaded.${restartSentence}`}{' '}
              <button
                ref={attentionRetry}
                type="button"
                onClick={() =>
                  // The retry removes this button while it reads, so the
                  // rail's heading takes focus on success (#1399) and the
                  // control that replaces it does when it fails again: Try
                  // again, or Reload on a newer build.
                  void attention.refetch().then((result) =>
                    focusAfterRetry(
                      () => (result.isSuccess ? attentionHeading.current : attentionRetry.current),
                      () => attentionRail.current,
                    ),
                  )
                }
              >
                Try again
              </button>
            </>
          ) : (
            'Loading attention…'
          )}
        </p>
      ) : attentionGroups.length === 0 &&
        !attention.hasNextPage &&
        !attention.isPlaceholderData &&
        !attention.isError ? (
        // An empty queue says why, so an empty rail never reads as broken. Under
        // a search the queue may be full elsewhere, and the search is one press
        // away from it. A read that starts at a later page can be empty while
        // earlier pages hold works, so only the first page speaks (#2224).
        <div className="attention-empty">
          <p>
            {search.attentionLibrary || search.attentionField || search.attentionReason ? (
              'No questions match these filters.'
            ) : search.q ? (
              <Isolates text={`No works matching “${isolated(search.q)}” need you.`} />
            ) : (
              'No works need you.'
            )}
          </p>
          {search.q ? (
            <button
              type="button"
              onClick={() => {
                headingAfterClear.current = true
                // A clear that never lands (a row chosen meanwhile, or a
                // failed navigation) must not pull focus at a later search.
                window.setTimeout(() => {
                  headingAfterClear.current = false
                }, 2000)
                clearSearch()
                attentionHeading.current?.focus()
              }}
            >
              Clear search
            </button>
          ) : null}
        </div>
      ) : (
        <>
          {attentionGroups.map((group, index) =>
            group[0] ? (
              <AttentionWorkGroup
                key={group[0].id}
                group={group}
                position={index + 1}
                search={search}
                selected={selected}
                placeholder={attention.isPlaceholderData}
                selectFromQueue={selectFromQueue}
              />
            ) : null,
          )}
          {attention.hasNextPage ? (
            <button
              ref={loadMoreButton}
              className="attention-load-more"
              type="button"
              aria-disabled={attention.isFetchingNextPage || undefined}
              onClick={() => fetchMore(false)}
            >
              {attention.isFetchingNextPage ? 'Loading more…' : 'Load more attention'}
            </button>
          ) : null}
          {attention.isFetchNextPageError && attention.error instanceof BuildMismatchError ? (
            <StaleBuildRead lead="More attention was not loaded." ref={moreRetry} />
          ) : attention.isFetchNextPageError ? (
            <p role="alert">
              {`More attention could not be loaded.${restartSentence}`}{' '}
              <button
                ref={moreRetry}
                type="button"
                onClick={() => {
                  // Try again leaves as the read starts; Load more, busy and
                  // still mounted, holds focus until the outcome takes it.
                  loadMoreButton.current?.focus({ preventScroll: true })
                  fetchMore(true)
                }}
              >
                Try again
              </button>
            </p>
          ) : null}
        </>
      )}
    </aside>
  )
}

// New reviewer questions that wait for the owner's press, beside the upgrade
// notice, with the press as Activity has it (decision 16). Once it goes, focus
// moves to the rail's heading.
function SpendingWaitingLine({
  http,
  heading,
}: {
  http: ReviewHttp
  heading: RefObject<HTMLHeadingElement | null>
}) {
  const spending = useReviewerSpending(http).data
  const waiting = shownWaiting(spending)
  // Only cover suggestions wait: said as a yes or no (decision 16).
  const suggestions =
    waiting === null && suggestionsHeld(spending) && (spending?.reached?.at ?? null) === null
  return spending === undefined || (waiting === null && !suggestions) ? null : (
    <div className="attention-spending">
      <p>
        {waiting === null ? suggestionsWaitingLine(spending) : attentionWaiting(spending, waiting)}
      </p>
      <AskUntilTheLimit
        revision={spending.revision}
        focusAfter={() => heading.current?.focus({ preventScroll: true })}
      />
    </div>
  )
}
