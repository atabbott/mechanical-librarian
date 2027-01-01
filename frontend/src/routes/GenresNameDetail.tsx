import { useInfiniteQuery, useQueryClient } from '@tanstack/react-query'
import type { QueryClient } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import {
  useContext,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  useSyncExternalStore,
} from 'react'
import type { FocusEvent, RefObject } from 'react'

import { AmbiguousMutationError, ApiError } from '../api/http'
import type {
  GenreApplyOffer,
  GenreApplyRequest,
  GenreApplyResult,
  GenreApplyStatus,
  GenreListView,
  GenreWork,
} from '../api/http'
import { Button } from '../components/Button'
import { Dropdown } from '../components/Dropdown'
import { Isolates } from '../components/Isolates'
import { StatusPill } from '../components/StatusPill'
import {
  both,
  changesSentHere,
  ChangeOwner,
  copy,
  fold,
  focusSoon,
  genreNames,
  isGenreName,
  liveGenres,
  stateOf,
  useGenreChange,
  number,
  workSearch,
  works,
} from '../genreList'
import type { OpenName } from '../genreList'
import { isolated } from '../labels'
import { policyChapterOf } from '../policyFields'
import {
  invalidateForegroundQueries,
  queryWorkClass,
  useRequiredQuery as useQuery,
} from '../queryWork'
import { requestKey } from '../reviewDecisionController'
import { useReviewContext } from '../router'
import { ChangeFailure } from './GenresChangeFailure'

// One name of Library → Genres, open beside the list: its state, its answer,
// and the works that hold it.

// ---------------------------------------------------------------- a name

function NameState({
  name,
  list,
  stateRef,
}: {
  name: OpenName
  list: GenreListView
  stateRef: RefObject<HTMLParagraphElement | null>
}) {
  return (
    <div className="genres-state">
      <p ref={stateRef} tabIndex={-1}>
        <strong>
          <Isolates text={stateOf(list, name.meaning)} />
        </strong>{' '}
        {name.mine ? <StatusPill tone="accent">{copy.yours}</StatusPill> : null}
      </p>
      {name.mine && name.starter && name.starter.kind !== 'unknown' ? (
        <p className="genres-note">
          <Isolates text={copy.starter(stateOf(list, name.starter))} />
        </p>
      ) : null}
    </div>
  )
}

/** One name's answer: one genre or two, left out, or a genre of its own. */
function NameAnswer({
  name,
  list,
  change,
  pickRef,
  onAnswered,
  onAdded,
}: {
  name: OpenName
  list: GenreListView
  change: ReturnType<typeof useGenreChange>
  pickRef: RefObject<HTMLDivElement | null>
  onAnswered: () => void
  /** The name is a genre of its own now, with no name row: open the genre. */
  onAdded: (name: string) => void
}) {
  const [first, setFirst] = useState('')
  const [second, setSecond] = useState('')
  const open = liveGenres(list)
    .slice()
    .sort((a, b) => a.name.localeCompare(b.name, 'en'))
    .map((genre) => ({ value: genre.id, label: genre.name }))
  const chosen = [first, second].filter(Boolean)
  const replace = name.meaning.kind !== 'unknown'
  const give = async (to: Parameters<typeof change.send>[0]) => {
    if (await change.send(to)) onAnswered()
  }
  return (
    <div className="genres-answer">
      <div className="genres-answer-pick" ref={pickRef}>
        <div>
          <span aria-hidden="true">{copy.genre}</span>
          <Dropdown
            ariaLabel={copy.genre}
            compact
            value={first}
            options={[{ value: '', label: copy.chooseGenre }, ...open]}
            onChange={(next) => {
              setFirst(next)
              if (next === second || !next) setSecond('')
            }}
          />
        </div>
        <div>
          <span aria-hidden="true">{copy.second}</span>
          <Dropdown
            ariaLabel={copy.second}
            compact
            value={second}
            options={[
              { value: '', label: copy.none },
              ...open.filter((genre) => genre.value !== first),
            ]}
            onChange={setSecond}
            disabled={!first}
          />
        </div>
      </div>
      <div className="genres-answer-actions">
        <Button
          type="button"
          variant={first ? 'primary' : 'secondary'}
          aria-disabled={!first || change.busy || undefined}
          onClick={
            first
              ? () =>
                  void give({ change: 'map_name', name_token: name.token, genres: chosen, replace })
              : undefined
          }
        >
          {copy.map(genreNames(list, chosen))}
        </Button>
        {name.meaning.kind === 'left_out' ? null : (
          <Button
            type="button"
            aria-disabled={change.busy || undefined}
            onClick={() => void give({ change: 'leave_out', name_token: name.token })}
          >
            {copy.leave}
          </Button>
        )}
        {isGenreName(list, name.name) ? null : (
          <Button
            type="button"
            aria-disabled={change.busy || undefined}
            onClick={() =>
              void change
                .send({ change: 'add_genre', name_token: name.token })
                .then((done) => done && onAdded(name.name))
            }
          >
            {copy.addAs}
          </Button>
        )}
      </div>
    </div>
  )
}

// Only the first read owns the Apply offer. Expanding this list reads four
// more works at a time without moving that offer or replacing earlier links.
function NameWorks({
  name,
  library,
  total,
  list,
  reading,
  refresh,
}: {
  name: OpenName
  library: string
  total: number
  list: readonly GenreWork[]
  reading: boolean
  refresh: () => void
}) {
  const { http } = useReviewContext()
  const [expanded, setExpanded] = useState(false)
  const more = useInfiniteQuery({
    queryKey: ['genres', 'works', library, name.token, 'more'],
    initialPageParam: 2,
    queryFn: (context) =>
      http.getGenreWorks(
        { library, name: name.token, page: context.pageParam },
        context.signal,
        queryWorkClass(context),
      ),
    getNextPageParam: (page, _pages, pageNumber) =>
      pageNumber * 4 < page.total ? pageNumber + 1 : undefined,
    enabled: expanded,
    retry: false,
    gcTime: 0,
  })
  const extra = more.data?.pages.flatMap((page) => page.works) ?? []
  const every = expanded && total > list.length ? [...list, ...extra] : list
  const shown = every.filter(
    (work, at) => every.findIndex((other) => other.work_id === work.work_id) === at,
  )
  // A write to a work that holds the name reads both lists again, and they
  // answer apart, so they are compared only once neither is being read. A
  // failed read keeps the earlier links beside Try again.
  const changed =
    every !== list &&
    !reading &&
    !more.isFetching &&
    !more.isError &&
    ((more.data?.pages.some((page) => page.total !== total || !page.works.length) ?? false) ||
      shown.length !== every.length)
  // A reread of what is shown keeps the button's words.
  const loading = more.isFetching && (!more.data || more.isFetchingNextPage || more.isError)
  const remaining = total - shown.length
  const links = useRef<HTMLOListElement>(null)
  const action = useRef<HTMLButtonElement>(null)
  const next = useRef<number | null>(null)
  useLayoutEffect(() => {
    if (next.current === null || more.isFetching) return
    const position = next.current
    next.current = null
    if (document.activeElement === action.current || document.activeElement === document.body) {
      const link = links.current?.querySelectorAll('a')[position]
      ;(link ?? action.current)?.focus()
    }
  }, [more.isFetching, shown.length, expanded])
  if (!total) return null
  return (
    <div className="genres-works">
      <p className="genres-note">
        <Isolates text={copy.heldBy(name.name)} />
      </p>
      <ol className="names-work-list" ref={links}>
        {(changed ? list : shown).map((work) => (
          <li key={work.work_id}>
            <Link to="/library" search={workSearch(work)}>
              <bdi>{work.title}</bdi>
            </Link>
            {work.authors.length ? (
              <ul className="names-work-authors">
                {work.authors.map((author, i) => (
                  <li key={`${author}-${String(i)}`}>
                    <bdi>{author}</bdi>
                  </li>
                ))}
              </ul>
            ) : null}
          </li>
        ))}
      </ol>
      {changed ? <p role="status">The works holding this name have changed.</p> : null}
      {expanded && more.isError ? <p role="alert">Could not load more works.</p> : null}
      {total > list.length ? (
        <div className="genres-answer-actions">
          <button
            ref={action}
            type="button"
            aria-expanded={expanded}
            aria-disabled={more.isFetching || undefined}
            onClick={() => {
              if (more.isFetching) return
              if (changed) {
                refresh()
                void more.refetch()
              } else if (!expanded) {
                next.current = list.length
                setExpanded(true)
              } else if (remaining > 0 || more.isError) {
                next.current = shown.length
                if (more.isError && !more.isFetchNextPageError) void more.refetch()
                else void more.fetchNextPage()
              } else setExpanded(false)
            }}
          >
            {changed
              ? 'Reload works'
              : loading
                ? 'Loading works…'
                : expanded && more.isError
                  ? 'Try again'
                  : remaining > 0
                    ? `Show ${copy.moreWorks(Math.min(remaining, expanded ? 4 : Math.max(4, extra.length)))}`
                    : 'Show fewer works'}
          </button>
          {expanded && remaining > 0 && !changed ? (
            <button
              type="button"
              onClick={() => {
                setExpanded(false)
                action.current?.focus()
              }}
            >
              Show fewer works
            </button>
          ) : null}
        </div>
      ) : null}
    </div>
  )
}

// ---------------------------------------------------------------- applying

const applyCopy = {
  apply: (n: number) => `Apply to ${works(n).toLowerCase()}`,
  stillHeld: (held: number, name: string) =>
    held > 200
      ? `No work has changed. ${number(held)} still hold ${isolated(name)}, and one answer reaches 200.`
      : copy.stillHeld(held, name),
  ask: (name: string, genres: readonly string[], n: number) =>
    genres.length
      ? `Write ${both(genres.map(isolated))} in place of ${isolated(name)} on ${works(n).toLowerCase()}? Pinned works and works you changed are skipped.`
      : `Remove ${isolated(name)} from ${works(n).toLowerCase()}? Pinned works and works you changed are skipped. A work with no other genre keeps it.`,
  applying: (n: number) => `Applying to ${works(n).toLowerCase()}…`,
  changed: (c: number) => `Changed ${works(c).toLowerCase()}.`,
  writing: (k: number) => `Writing genres to ${works(k).toLowerCase()}…`,
  soFar: (c: number, k: number) => `Changed ${number(c)} of ${works(k).toLowerCase()} so far.`,
  partWay: (c: number, k: number) =>
    `Changed ${number(c)} of ${works(k).toLowerCase()}, then Audiobookshelf did not answer.`,
  noneAnswered: 'Audiobookshelf did not answer, so no work has changed.',
  none: 'No work has changed.',
  noneOf: (n: number) =>
    n === 1 ? 'The work did not change.' : `None of the ${number(n)} works changed.`,
  held: (pinned: number, yours: number) =>
    `Skipped ${[
      pinned ? `${number(pinned)} pinned` : '',
      yours ? `${number(yours)} you changed` : '',
    ]
      .filter(Boolean)
      .join(' and ')}.`,
  noPermission: (n: number) => `Skipped ${number(n)} in a library without write permission.`,
  full: (n: number) => `Skipped ${number(n)} that already ${n === 1 ? 'holds' : 'hold'} 32 genres.`,
  didNotChange: (n: number) => `${number(n)} did not change.`,
  groupChanged: (name: string) =>
    `The works that hold ${isolated(name)} changed. Nothing was saved.`,
  leftUnchanged: (n: number, elsewhere: boolean) =>
    `The genre list changed${elsewhere ? ' in another window' : ''}, so ${n === 1 ? '1 work was' : `${number(n)} works were`} left unchanged.`,
  notApplied: (name: string) => `The answer for ${isolated(name)} was not applied.`,
  noAnswer: (name: string) =>
    `Mechanical Librarian did not answer. Try again to finish applying the answer for ${isolated(name)}.`,
  notRetried: 'Nothing was tried again.',
  more: (n: number, name: string) =>
    `${number(n)} more still ${n === 1 ? 'holds' : 'hold'} ${isolated(name)}.`,
}
const activitySearch = { eventType: 'all', rangeDays: 30, page: 1, pageSize: 25 } as const

/**
 * Why a press ended without an answer to show. `silent`: no answer came, so the
 * press may have reached the server; `refused`: the server refused it for a
 * reason the screen does not name. The rest are named refusals.
 */
type ApplyFailure = 'conflict' | 'group' | 'paused' | 'ignored' | 'refused' | 'silent'
const applyFailureOf = (error: unknown): ApplyFailure => {
  // A lost or unreadable answer, or the server failing on its side: the press
  // may have been applied.
  if (
    !(error instanceof ApiError) ||
    error instanceof AmbiguousMutationError ||
    error.status < 400 ||
    error.status >= 500
  )
    return 'silent'
  switch (error.code) {
    // The answer or the list moved since the works were read: read them again.
    case 'genre_list_changed':
    case 'not_applicable':
      return 'conflict'
    case 'genre_group_changed':
      return 'group'
    case 'writes_paused':
      return 'paused'
    case 'genres_ignored':
      return 'ignored'
    default:
      return 'refused'
  }
}

type Attempt =
  { kind: 'apply'; request: GenreApplyRequest; key: string } | { kind: 'retry'; id: string }
/**
 * One name's press, kept outside the screen so it outlives a switch of name or
 * library: whether the confirmation is open, whether a request runs, the last
 * request that got no answer or a refusal (every way on sends it again, under
 * its own key), and what this page's last press answered.
 */
interface Press {
  asking: boolean
  sending: boolean
  attempt: Attempt | null
  failure: ApplyFailure | undefined
  posted: GenreApplyResult | undefined
  // When the answer arrived: a works read that ends later has caught up.
  postedAt: number
  // A press the list change stopped: how many works it left, and whether
  // this window sent no list change while it ran.
  left: { n: number; elsewhere: boolean } | undefined
}
const idlePress: Press = {
  asking: false,
  sending: false,
  attempt: null,
  failure: undefined,
  posted: undefined,
  postedAt: 0,
  left: undefined,
}
class Presses {
  private readonly all = new Map<string, Press>()
  private readonly listeners = new Set<() => void>()
  get = (key: string) => this.all.get(key) ?? idlePress
  set = (key: string, patch: Partial<Press>) => {
    this.all.set(key, { ...this.get(key), ...patch })
    for (const listener of this.listeners) listener()
  }
  subscribe = (listener: () => void) => {
    this.listeners.add(listener)
    return () => {
      this.listeners.delete(listener)
    }
  }
}
const pressStores = new WeakMap<QueryClient, Presses>()
const pressesOf = (client: QueryClient) => {
  let store = pressStores.get(client)
  if (!store) {
    store = new Presses()
    pressStores.set(client, store)
  }
  return store
}
// A press belongs to one answer of one name: a changed answer starts afresh.
const pressKey = (list: GenreListView, name: OpenName) =>
  JSON.stringify([list.library ?? '', name.token, name.meaning])
function usePress(key: string) {
  const store = pressesOf(useQueryClient())
  const press = useSyncExternalStore(store.subscribe, () => store.get(key))
  return { press, store }
}

/**
 * Keeps focus off the page body: when the element that held focus inside this
 * part of the page leaves it, focus moves to what stands in its place.
 */
function useFocusKeeper(fallback: () => HTMLElement | null | undefined) {
  const last = useRef<HTMLElement | null>(null)
  useLayoutEffect(() => {
    const was = last.current
    if (!was || was.isConnected) return
    last.current = null
    const now = document.activeElement
    if (now && now !== document.body) return
    fallback()?.focus({ preventScroll: true })
  })
  return {
    onFocus: (event: FocusEvent) => {
      if (event.target instanceof HTMLElement) last.current = event.target
    },
  }
}

/**
 * The works not changed for a reason the screen does not name: being prepared
 * again, no review case, changed since shown, no other genre, or a write that
 * ended unwritten. Activity names each.
 */
const unnamed = (status: GenreApplyStatus) =>
  status.skipped.preparing +
  status.skipped.no_case +
  status.skipped.changed +
  status.skipped.no_other_genre +
  status.not_changed

/** What an application did, first sentence first, each non-zero count after. */
function ApplyResult({ status }: { status: GenreApplyStatus }) {
  const { pinned, yours, no_permission: noPermission, full } = status.skipped
  const other = unnamed(status)
  const named = pinned + yours + noPermission + full
  // Nothing changed, and only for reasons Activity names: one sentence says so.
  const onlyUnnamed =
    status.writing === 0 &&
    status.stopped_connection === 0 &&
    status.changed === 0 &&
    named === 0 &&
    other > 0
  const first =
    status.writing > 0
      ? status.changed > 0
        ? applyCopy.soFar(status.changed, status.chosen)
        : applyCopy.writing(status.writing)
      : status.stopped_connection > 0
        ? status.changed > 0
          ? applyCopy.partWay(status.changed, status.chosen)
          : applyCopy.noneAnswered
        : status.changed > 0
          ? applyCopy.changed(status.changed)
          : onlyUnnamed
            ? applyCopy.noneOf(other)
            : applyCopy.none
  const rest = [
    pinned || yours ? applyCopy.held(pinned, yours) : '',
    noPermission ? applyCopy.noPermission(noPermission) : '',
    full ? applyCopy.full(full) : '',
    other && !onlyUnnamed ? applyCopy.didNotChange(other) : '',
  ].filter(Boolean)
  return (
    <>
      {[first, ...rest].join(' ')}
      {other ? (
        <>
          {' '}
          <Link
            to="/activity"
            search={{
              ...activitySearch,
              q: status.activity.q,
              rangeDays: status.activity.range_days,
            }}
          >
            Activity
          </Link>{' '}
          says why.
        </>
      ) : null}
    </>
  )
}

/**
 * Applying a name's answer to the works that hold it, at most 200 a press: the
 * held note with its button, the confirmation in its place, then the result.
 * One press is one application under one idempotency key. A press that got no
 * answer may have reached the server, so every way on sends it again under the
 * same key, and works already reached are not reached twice.
 */
function ApplyAnswer({
  name,
  list,
  offer,
  readAt,
  holding,
}: {
  name: OpenName
  list: GenreListView
  offer: GenreApplyOffer
  /** When the works read that carries `offer` arrived. */
  readAt: number
  holding: number
}) {
  const { http } = useReviewContext()
  const client = useQueryClient()
  const owner = useContext(ChangeOwner)
  const key = pressKey(list, name)
  const { press, store } = usePress(key)
  const set = (patch: Partial<Press>) => store.set(key, patch)
  const { asking, sending, failure, posted, left } = press
  const areaRef = useRef<HTMLDivElement>(null)
  const applyRef = useRef<HTMLButtonElement>(null)
  const confirmRef = useRef<HTMLDivElement>(null)
  const confirmApplyRef = useRef<HTMLButtonElement>(null)
  const retryRef = useRef<HTMLButtonElement>(null)
  const resultRef = useRef<HTMLParagraphElement>(null)
  // The confirmation takes focus when it opens here, not when a press that
  // was sending is shown again on return.
  const wasAsking = useRef(asking)
  useEffect(() => {
    if (asking && !wasAsking.current) confirmRef.current?.focus()
    wasAsking.current = asking
  }, [asking])
  // Leaving closes a confirmation that has nothing running or unanswered.
  useEffect(
    () => () => {
      const now = store.get(key)
      if (now.asking && !now.sending && !now.failure) store.set(key, { asking: false })
    },
    [store, key],
  )
  // The newest application of this answer as the works read says it, unless
  // this page just made one the read has not caught up with. A read that
  // ended after the answer has caught up, even when another window has
  // applied the answer again since.
  const caughtUp = readAt >= press.postedAt
  const status = posted && !caughtUp ? posted : offer.latest
  useEffect(() => {
    if (posted && caughtUp) store.set(key, { posted: undefined })
  }, [posted, caughtUp, store, key])
  const genres = name.meaning.kind === 'genres' ? genreNames(list, name.meaning.genres) : []
  const refresh = () =>
    invalidateForegroundQueries(client, { queryKey: ['genres', 'works', list.library ?? ''] })
  // A press with no answer yet is the only one this answer may send.
  const unanswered = failure === 'silent' || failure === 'refused' ? press.attempt : null
  const unansweredApply = unanswered?.kind === 'apply' ? unanswered : null
  // The works a press reaches: those of the press with no answer, while there is one.
  const n = (unansweredApply?.request ?? offer).works.length
  const send = async (attempt: Attempt) => {
    if (store.get(key).sending) return
    const tally = changesSentHere(client)
    const before = { sent: tally.sent, open: tally.open }
    store.set(key, { sending: true, attempt, left: undefined })
    try {
      const result =
        attempt.kind === 'apply'
          ? await http.applyGenreAnswer(attempt.request, attempt.key)
          : await http.retryGenreApplication(attempt.id)
      const leftCount =
        result.stopped === 'genre_list_changed'
          ? result.listed -
            result.chosen -
            Object.values(result.skipped).reduce((sum, count) => sum + count, 0)
          : 0
      store.set(key, {
        sending: false,
        asking: false,
        attempt: null,
        failure: undefined,
        posted: result,
        postedAt: Date.now(),
        left:
          leftCount > 0
            ? { n: leftCount, elsewhere: tally.sent === before.sent && before.open === 0 }
            : undefined,
      })
      // The result line replaces the control that was pressed, unless the
      // owner has moved on.
      const here = () => {
        const now = document.activeElement
        return !now || now === document.body || areaRef.current?.contains(now) === true
      }
      const moveFocus = here()
      await refresh()
      if (moveFocus) focusSoon(() => (here() ? resultRef.current : null))
    } catch (error) {
      const next = applyFailureOf(error)
      store.set(key, {
        sending: false,
        failure: next,
        attempt: next === 'silent' || next === 'refused' ? attempt : null,
      })
      // A retry with no answer may have moved works on: read how they stand.
      if (attempt.kind === 'retry' && next === 'silent') void refresh()
    }
  }
  const apply = () => {
    if (sending) return
    void send(
      unansweredApply ?? {
        kind: 'apply',
        request: {
          library: list.library ?? '',
          revision: offer.revision,
          name_token: name.token,
          group_digest: offer.group_digest,
          works: offer.works,
        },
        key: requestKey(),
      },
    )
  }
  const cancel = () => {
    if (sending) return
    // A press with no answer stays, so the next press sends it again.
    set({ asking: false, failure: unansweredApply ? failure : undefined })
    focusSoon(() => applyRef.current)
  }
  const reload = () => {
    set({ failure: undefined, asking: false, attempt: null, left: undefined })
    void invalidateForegroundQueries(client, { queryKey: ['genres'] }).then(() =>
      focusSoon(() => applyRef.current ?? owner.home.current()),
    )
  }
  const keeper = useFocusKeeper(
    () =>
      [confirmApplyRef, retryRef, applyRef, resultRef]
        .map((ref) => ref.current)
        .find((element) => element?.isConnected && element.textContent) ?? owner.home.current(),
  )
  const partWay = status?.writing === 0 && status.stopped_connection > 0
  // A retry with no answer that did reach the server: once the works read shows
  // it moved on, the result line says how it went.
  const retryOvertaken =
    press.attempt?.kind === 'retry' && !sending && failure !== undefined && !partWay
  useEffect(() => {
    if (retryOvertaken) store.set(key, { failure: undefined, attempt: null })
  }, [retryOvertaken, store, key])
  const applyButton = (
    <button
      type="button"
      className="button-secondary"
      ref={applyRef}
      onClick={() => {
        set({ asking: true, failure: unansweredApply ? failure : undefined })
      }}
    >
      {applyCopy.apply(n)}
    </button>
  )
  return (
    <div className="genres-apply-area" ref={areaRef} onFocus={keeper.onFocus}>
      {/* One place for the result, the progress and the part-way line. */}
      <div className={partWay ? 'genres-apply' : 'genres-result-place'}>
        <p className="genres-result" ref={resultRef} tabIndex={-1} role="status">
          {status ? <ApplyResult status={status} /> : null}
        </p>
        {partWay ? (
          <button
            type="button"
            className="button-secondary"
            ref={retryRef}
            aria-disabled={sending || undefined}
            onClick={
              sending
                ? undefined
                : () => void send(unanswered ?? { kind: 'retry', id: status.application_id })
            }
          >
            {applyCopy.apply(status.stopped_connection)}
          </button>
        ) : null}
      </div>
      {asking ? (
        <div
          className="genres-confirm genres-apply-confirm"
          role="group"
          aria-label={applyCopy.apply(n)}
          tabIndex={-1}
          ref={confirmRef}
          onKeyDown={(event) => {
            if (event.key !== 'Escape') return
            event.preventDefault()
            cancel()
          }}
        >
          <p>
            <Isolates text={applyCopy.ask(name.name, genres, n)} />
          </p>
          <button
            type="button"
            className="button-primary"
            ref={confirmApplyRef}
            aria-disabled={sending || undefined}
            onClick={apply}
          >
            {applyCopy.apply(n)}
          </button>
          <Button type="button" aria-disabled={sending || undefined} onClick={cancel}>
            {copy.cancel}
          </Button>
          <p className="genres-apply-sending" role="status">
            {sending ? applyCopy.applying(n) : ''}
          </p>
        </div>
      ) : partWay ? null : status ? (
        status.writing === 0 && offer.listing_total > 0 && n > 0 ? (
          <div className="genres-apply">
            <p>
              <Isolates text={applyCopy.more(offer.listing_total, name.name)} />
            </p>
            {applyButton}
          </div>
        ) : null
      ) : n > 0 ? (
        <div className="genres-apply">
          <p>
            <Isolates text={applyCopy.stillHeld(holding, name.name)} />
          </p>
          {applyButton}
        </div>
      ) : holding > 0 ? (
        <p className="genres-note genres-held-note">
          <Isolates text={copy.stillHeld(holding, name.name)} />
        </p>
      ) : null}
      {left && !failure ? (
        <div className="covers-failure" role="alert">
          <p>{applyCopy.leftUnchanged(left.n, left.elsewhere)}</p>
          {left.elsewhere ? (
            <button type="button" onClick={reload}>
              {copy.reload}
            </button>
          ) : null}
        </div>
      ) : null}
      {failure ? (
        <div className="covers-failure" role="alert">
          {failure === 'paused' ? (
            <p>
              Writes are paused, so nothing was saved. Resume writes in{' '}
              <Link to="/activity" search={activitySearch}>
                Activity
              </Link>
              .
            </p>
          ) : failure === 'ignored' ? (
            <p>
              Genres are set to Ignore in{' '}
              <Link to="/policy" search={{ section: policyChapterOf('genres') }}>
                Policy
              </Link>
              , so nothing was saved.
            </p>
          ) : press.attempt?.kind === 'retry' ? (
            // The part-way box's own button tries again. With no answer, the
            // server may have tried some or all of the works.
            <p>
              <Isolates
                text={failure === 'silent' ? applyCopy.noAnswer(name.name) : applyCopy.notRetried}
              />
            </p>
          ) : (
            <>
              <p>
                <Isolates
                  text={
                    failure === 'conflict'
                      ? copy.conflict
                      : failure === 'group'
                        ? applyCopy.groupChanged(name.name)
                        : failure === 'silent'
                          ? applyCopy.noAnswer(name.name)
                          : applyCopy.notApplied(name.name)
                  }
                />
              </p>
              <button
                type="button"
                aria-disabled={sending || undefined}
                onClick={unansweredApply ? apply : reload}
              >
                {unansweredApply ? copy.retry : copy.reload}
              </button>
            </>
          )}
        </div>
      ) : null}
    </div>
  )
}

export function NameDetail({
  name,
  list,
  titleRef,
  titleId,
  next,
  onAdded,
}: {
  name: OpenName
  list: GenreListView
  titleRef: RefObject<HTMLHeadingElement | null>
  titleId: string
  next: (() => void) | undefined
  onAdded: (name: string) => void
}) {
  const { http } = useReviewContext()
  const change = useGenreChange(list)
  const [changing, setChanging] = useState(false)
  const stateRef = useRef<HTMLParagraphElement>(null)
  const pickRef = useRef<HTMLDivElement>(null)
  const held = useQuery({
    queryKey: ['genres', 'works', list.library ?? '', name.token] as const,
    queryFn: (context) =>
      http.getGenreWorks(
        { library: list.library ?? '', name: name.token },
        context.signal,
        queryWorkClass(context),
      ),
    enabled: name.held !== 0,
    retry: false,
  })
  const holding = held.data?.total ?? 0
  const focusState = () => focusSoon(() => stateRef.current)
  const focusPicker = () =>
    focusSoon(() => pickRef.current?.querySelector<HTMLButtonElement>('button'))
  const answering = !name.mine || changing
  // While this answer's press is being sent, the answer stays as it was sent.
  const { press } = usePress(pressKey(list, name))
  const keeper = useFocusKeeper(() => titleRef.current)
  const selfGenre =
    name.meaning.kind === 'genres' &&
    genreNames(list, name.meaning.genres).some((genre) => fold(genre) === fold(name.name))
  return (
    <div className="genres-detail-body" onFocus={keeper.onFocus}>
      <h2 className="genres-title" id={titleId} ref={titleRef} tabIndex={-1}>
        <bdi>{name.name}</bdi>
      </h2>
      {name.meaning.kind === 'unknown' && !name.mine ? (
        name.held !== undefined && name.offered !== undefined ? (
          <p className="genres-note">{copy.usesUnknown(name.held, name.offered)}</p>
        ) : (
          <NameState name={name} list={list} stateRef={stateRef} />
        )
      ) : (
        <NameState name={name} list={list} stateRef={stateRef} />
      )}
      {name.mine && !changing && name.meaning.kind !== 'unknown' && !selfGenre ? (
        held.data?.apply ? (
          <ApplyAnswer
            name={name}
            list={list}
            offer={held.data.apply}
            readAt={held.dataUpdatedAt}
            holding={holding}
          />
        ) : holding > 0 ? (
          <p className="genres-note genres-held-note">
            <Isolates text={copy.stillHeld(holding, name.name)} />
          </p>
        ) : null
      ) : null}
      {held.isLoadingError ? (
        <div className="covers-failure" role="alert">
          <p>{copy.failed}</p>
          <button
            type="button"
            onClick={() =>
              // Try again goes with the failure, so focus returns to the name.
              void held.refetch().then((again) => {
                if (!again.isError) focusSoon(() => titleRef.current)
              })
            }
          >
            {copy.retry}
          </button>
        </div>
      ) : null}
      {answering ? (
        <NameAnswer
          name={name}
          list={list}
          change={change}
          pickRef={pickRef}
          onAnswered={() => {
            setChanging(false)
            focusState()
          }}
          onAdded={onAdded}
        />
      ) : (
        <div className="genres-answer-actions">
          {next ? (
            <Button type="button" variant="primary" onClick={next}>
              {copy.next}
            </Button>
          ) : null}
          <Button
            type="button"
            aria-disabled={change.busy || press.sending || undefined}
            onClick={
              press.sending
                ? undefined
                : () =>
                    void change
                      .send({ change: 'undo_name', name_token: name.token })
                      .then((done) => done && focusPicker())
            }
          >
            {copy.undo}
          </Button>
          <Button
            type="button"
            aria-disabled={press.sending || undefined}
            onClick={
              press.sending
                ? undefined
                : () => {
                    change.clear()
                    setChanging(true)
                    focusPicker()
                  }
            }
          >
            {copy.change}
          </Button>
        </div>
      )}
      <ChangeFailure
        change={change}
        notSaved={copy.notSaved(name.name)}
        typed={name.name}
        onRetry={() => {
          const adding = change.failed() === 'add_genre'
          void change.retry().then((done) => {
            if (!done) return
            if (adding) return onAdded(name.name)
            setChanging(false)
            if (name.mine) focusPicker()
            else focusState()
          })
        }}
      />
      {held.data ? (
        <NameWorks
          key={held.data.library}
          name={name}
          library={held.data.library}
          total={holding}
          list={held.data.works}
          reading={held.isFetching}
          refresh={() => void held.refetch()}
        />
      ) : null}
    </div>
  )
}
