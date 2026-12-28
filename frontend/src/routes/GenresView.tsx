import { useQueryClient } from '@tanstack/react-query'
import { Link, useNavigate } from '@tanstack/react-router'
import {
  createContext,
  useContext,
  useEffect,
  useId,
  useRef,
  useState,
  useSyncExternalStore,
} from 'react'
import type { KeyboardEvent, ReactNode, RefObject } from 'react'

import { ApiError } from '../api/http'
import type {
  GenreChange,
  GenreListView,
  GenreMeaning,
  GenreName,
  GenreReason,
  GenreRow,
  GenreUnknownName,
  GenreWork,
  LibrarySearch,
} from '../api/http'
import { Button } from '../components/Button'
import { Dropdown } from '../components/Dropdown'
import { Isolates } from '../components/Isolates'
import { LibraryViewSwitch } from '../components/LibraryViewSwitch'
import { ListSearch } from '../components/ListControls'
import { StatusPill } from '../components/StatusPill'
import { bookSearch } from '../coverDecision'
import { isolated } from '../labels'
import { boundedSearchName } from '../libraryWork'
import {
  invalidateForegroundQueries,
  queryWorkClass,
  useRequiredQuery as useQuery,
  useRetainedQuery,
} from '../queryWork'
import { requestKey } from '../reviewDecisionController'
import { libraryRoute, usePreparation, useReviewContext } from '../router'

// Library's Genres view (#1347, ADR-0118): one library's genre list, with the
// names its works hold or its sources send that the list does not know first,
// and the open row beside the list. A change is a row in the list's ledger and
// writes nothing to any work. A listed name travels in the address and in
// requests only as the token the server issued for it, never as text.

const number = (n: number) => n.toLocaleString('en-US')
const works = (n: number) => (n === 0 ? 'No works' : `${number(n)} ${n === 1 ? 'work' : 'works'}`)
const names = (n: number) => `${number(n)} ${n === 1 ? 'name' : 'names'}`
const both = (parts: readonly string[]) => parts.join(' and ')
// A name's key as near as the browser can read it; the server decides.
const fold = (text: string) => text.trim().normalize('NFC').toLowerCase()

const reasonOrder: readonly GenreReason[] = [
  'yours',
  'format',
  'too_broad',
  'says_nothing',
  'different_things',
  'subject',
  'place_language',
]
const reasonNames: Record<GenreReason, string> = {
  yours: 'Left out by you',
  format: 'Format',
  too_broad: 'Too broad',
  says_nothing: 'Says nothing about the book',
  different_things: 'Means different things',
  subject: 'Subject',
  place_language: 'Place or language',
}
const lowerReason = (reason: GenreReason) =>
  reasonNames[reason].charAt(0).toLowerCase() + reasonNames[reason].slice(1)

const copy = {
  heading: 'Genres',
  library: 'Library',
  search: 'Search genres and names',
  unknown: 'Unknown names',
  genres: 'Genres',
  names: 'Names',
  leftOut: 'Left out',
  unknownCount: (n: number) =>
    n === 0 ? 'No unknown names.' : `${number(n)} unknown ${n === 1 ? 'name' : 'names'}`,
  more: (n: number) => `Show ${number(n)} more`,
  addGenre: 'Add a genre',
  genre: 'Genre',
  second: 'Second genre',
  chooseGenre: 'Choose a genre',
  none: 'None',
  map: (to: readonly string[]) => (to.length ? `Map to ${both(to)}` : 'Map to a genre'),
  leave: 'Leave out',
  addAs: 'Add as a genre',
  alsoMeans: (to: readonly string[]) => `Also means ${both(to)}`,
  reasonHeading: (reason: GenreReason) =>
    reason === 'yours' ? reasonNames.yours : `Left out: ${lowerReason(reason)}`,
  isUnknown: 'Unknown',
  yours: 'Your change',
  added: 'Added by you',
  removed: 'Removed by you',
  starter: (state: string) => `Starter list: ${state.charAt(0).toLowerCase()}${state.slice(1)}`,
  starterGenre: (was: string) => `Starter list: ${isolated(was)}`,
  undo: 'Undo',
  change: 'Change',
  usesUnknown: (held: number, offered: number) =>
    held && offered
      ? `On ${works(held).toLowerCase()}. Sources offer it for ${number(offered)} more.`
      : held
        ? `On ${works(held).toLowerCase()}.`
        : `On no work. Sources offer it for ${works(offered).toLowerCase()}.`,
  stillHeld: (held: number, name: string) =>
    `No work has changed. ${number(held)} still ${held === 1 ? 'holds' : 'hold'} ${isolated(name)}.`,
  heldBy: (name: string) => `Works that hold ${isolated(name)}`,
  moreWorks: (n: number) => `${number(n)} more ${n === 1 ? 'work' : 'works'}`,
  cancel: 'Cancel',
  next: 'Next unknown name',
  rename: 'Rename',
  remove: 'Remove',
  save: 'Save',
  genreName: 'Genre name',
  removeAsk: (genre: string, only: number) =>
    only === 0
      ? `Remove ${isolated(genre)}? Works keep the genres they hold.`
      : only === 1
        ? `Remove ${isolated(genre)}? Its 1 name becomes unknown. Works keep the genres they hold.`
        : `Remove ${isolated(genre)}? Its ${number(only)} names become unknown. Works keep the genres they hold.`,
  removeGenre: 'Remove genre',
  namesOf: (genre: string) => `Names that mean ${genre}`,
  noNames: (genre: string) => `No other name means ${isolated(genre)}.`,
  addName: 'Add a name',
  add: 'Add',
  taken: (name: string, state: string) =>
    `${isolated(name)}: ${state.charAt(0).toLowerCase()}${state.slice(1)} now.`,
  move: (genre: string) => `Move it to ${isolated(genre)}`,
  isGenre: (name: string) => `${isolated(name)} is already a genre.`,
  choose: 'Choose a name or a genre.',
  back: 'All genres',
  noMatch: (q: string) => `No genre or name matches “${isolated(q)}”.`,
  clear: 'Clear search',
  loading: 'Loading genres…',
  failed: 'Genres could not be loaded.',
  retry: 'Try again',
  notSaved: (name: string) => `The answer for ${isolated(name)} was not saved.`,
  notChanged: (genre: string) => `${isolated(genre)} was not changed.`,
  conflict: 'The genre list changed in another window. Nothing was saved.',
  reload: 'Reload genres',
  tooLong: 'Use a name of 512 characters or fewer.',
  unsafe: 'Use a name without a web address, a file path or hidden characters.',
  ownerRowsFull:
    'This library holds 2,000 names and genres of your own, the most it can. Remove one to add another.',
  changesFull: "This library's genre list has had 20,000 changes, the most it can keep.",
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

/** One name as the detail shows it, from the list, an unknown page or a search. */
interface OpenName {
  token: string
  name: string
  meaning: GenreMeaning
  starter: GenreMeaning | null
  mine: boolean
  held?: number
  offered?: number
}
type Open =
  | { kind: 'name'; token: string }
  | { kind: 'genre'; id: string }
  | { kind: 'left'; reason: GenreReason }
  | { kind: 'new' }
const parseOpen = (open: string | undefined): Open | undefined => {
  if (!open) return undefined
  if (open === 'new') return { kind: 'new' }
  const [kind, value = ''] = open.split(':')
  return kind === 'name'
    ? { kind: 'name', token: value }
    : kind === 'genre'
      ? { kind: 'genre', id: value }
      : { kind: 'left', reason: value as GenreReason }
}
const openValue = (open: Open) =>
  open.kind === 'new'
    ? 'new'
    : open.kind === 'name'
      ? `name:${open.token}`
      : open.kind === 'genre'
        ? `genre:${open.id}`
        : `left:${open.reason}`

const liveGenres = (list: GenreListView) => list.genres.filter((genre) => genre.state !== 'removed')
const genreNames = (list: GenreListView, ids: readonly string[]) =>
  ids.map((id) => list.genres.find((genre) => genre.id === id)?.name ?? '')
const stateOf = (list: GenreListView, meaning: GenreMeaning) =>
  meaning.kind === 'genres'
    ? `Means ${both(genreNames(list, meaning.genres))}`
    : meaning.kind === 'left_out'
      ? meaning.reason === 'yours'
        ? 'Left out'
        : `Left out: ${lowerReason(meaning.reason)}`
      : copy.isUnknown
const isGenreName = (list: GenreListView, name: string) =>
  liveGenres(list).some((genre) => fold(genre.name) === fold(name))
const genrePill = (genre: GenreRow) =>
  genre.state === 'removed' ? (
    <StatusPill tone="danger">{copy.removed}</StatusPill>
  ) : genre.state === 'added' ? (
    <StatusPill tone="accent">{copy.added}</StatusPill>
  ) : genre.state === 'renamed' ? (
    <StatusPill tone="accent">{copy.yours}</StatusPill>
  ) : null

/**
 * Focus moves once React has rendered what replaced the control that was
 * used: two timer turns, as `focusAfterRetry` waits.
 */
const focusSoon = (target: () => HTMLElement | null | undefined) =>
  window.setTimeout(() => window.setTimeout(() => target()?.focus({ preventScroll: true })))

/** A work opens its review case when it has one, else its own Library row, as Names does. */
const workSearch = (work: GenreWork): LibrarySearch =>
  work.review_case_id
    ? bookSearch(work.review_case_id)
    : { lens: 'all', q: boundedSearchName(work.title), work: work.work_id }

// ---------------------------------------------------------------- changes

type Failure =
  { kind: 'conflict' } | { kind: 'field'; text: string; taken?: string } | { kind: 'retry' }
const failureOf = (error: unknown): Failure => {
  if (!(error instanceof ApiError)) return { kind: 'retry' }
  switch (error.code) {
    case 'genre_list_changed':
      return { kind: 'conflict' }
    case 'name_too_long':
      return { kind: 'field', text: copy.tooLong }
    case 'name_unsafe':
      return { kind: 'field', text: copy.unsafe }
    case 'owner_rows_full':
      return { kind: 'field', text: copy.ownerRowsFull }
    case 'changes_full':
      return { kind: 'field', text: copy.changesFull }
    case 'genre_exists':
      return { kind: 'field', text: '', taken: 'genre' }
    case 'invalid':
      // Refused for good, so no Try again: the change's own sentence alone.
      return { kind: 'field', text: '' }
    default:
      return { kind: 'retry' }
  }
}

/**
 * The view's one change in progress, by the id of the control set that started
 * it: only that set shows a failure, so a refusal left from an earlier change
 * goes once another starts.
 */
const ChangeOwner = createContext<{
  active: string
  claim: (id: string) => void
  // Where Reload genres puts focus when the refused control is gone after
  // the list is read again: the detail's heading, or the list's.
  home: { current: () => HTMLElement | null }
}>({
  active: '',
  claim: () => undefined,
  home: { current: () => null },
})

/**
 * One change at a time to the list at the revision on screen. A retry sends
 * the same change under the same key, so a change that landed is replayed,
 * never made twice. Success waits for the list to be read again.
 */
function useGenreChange(list: GenreListView) {
  const { http } = useReviewContext()
  const client = useQueryClient()
  const id = useId()
  const owner = useContext(ChangeOwner)
  const [busy, setBusy] = useState(false)
  const [failure, setFailure] = useState<Failure>()
  const last = useRef<{ change: GenreChange; key: string } | null>(null)
  // The control a change was sent from, where Reload genres returns focus.
  const sentFrom = useRef<HTMLElement | null>(null)
  const run = async (attempt: { change: GenreChange; key: string }) => {
    owner.claim(id)
    last.current = attempt
    setBusy(true)
    setFailure(undefined)
    try {
      await http.changeGenreList(attempt.change, attempt.key)
      last.current = null
      await invalidateForegroundQueries(client, { queryKey: ['genres'] })
      return true
    } catch (error) {
      setFailure(failureOf(error))
      return false
    } finally {
      setBusy(false)
    }
  }
  return {
    busy,
    failure: owner.active === id ? failure : undefined,
    send: (
      change: Omit<GenreChange, 'library' | 'revision' | 'replace'> & { replace?: boolean },
    ) => {
      if (busy) return Promise.resolve(false)
      sentFrom.current =
        document.activeElement instanceof HTMLElement ? document.activeElement : null
      return run({
        change: {
          library: list.library ?? '',
          revision: list.revision,
          replace: false,
          ...change,
        },
        key: requestKey(),
      })
    },
    /** The change Try again would send. */
    failed: () => last.current?.change.change,
    retry: () => (last.current && !busy ? run(last.current) : Promise.resolve(false)),
    reload: () => {
      setFailure(undefined)
      last.current = null
      const back = sentFrom.current
      void invalidateForegroundQueries(client, { queryKey: ['genres'] }).then(() =>
        focusSoon(() => (back?.isConnected ? back : owner.home.current())),
      )
    },
    clear: () => setFailure(undefined),
  }
}

/** What a failed change says beside its control; focus stays where it was. */
function ChangeFailure(props: {
  change: ReturnType<typeof useGenreChange>
  /** The sentence for a change that was not saved, with Try again. */
  notSaved: string
  /** The name a `genre_exists` refusal names. */
  typed?: string
  onRetry: () => void
}) {
  const failure = props.change.failure
  if (!failure) return null
  if (failure.kind === 'field')
    return (
      <p className="genres-field-note" role="alert">
        <Isolates
          text={failure.taken ? copy.isGenre(props.typed ?? '') : failure.text || props.notSaved}
        />
      </p>
    )
  return (
    <div className="covers-failure" role="alert">
      <p>
        <Isolates text={failure.kind === 'conflict' ? copy.conflict : props.notSaved} />
      </p>
      <button
        type="button"
        onClick={failure.kind === 'conflict' ? props.change.reload : props.onRetry}
      >
        {failure.kind === 'conflict' ? copy.reload : copy.retry}
      </button>
    </div>
  )
}

/**
 * What the server knows of a typed name, 200 ms after the last key, each
 * earlier request given up. Only an answer for the text now typed is returned.
 */
function useTypedSearch(library: string, typed: string) {
  const { http } = useReviewContext()
  const wanted = typed.trim()
  const [settled, setSettled] = useState(wanted)
  useEffect(() => {
    const timer = window.setTimeout(() => setSettled(wanted), 200)
    return () => window.clearTimeout(timer)
  }, [wanted])
  const read = useRetainedQuery({
    queryKey: ['genres', 'search', library, settled] as const,
    queryFn: (context) =>
      http.searchGenres({ library, q: settled }, context.signal, queryWorkClass(context)),
    enabled: settled.length > 0,
    retry: false,
  })
  const current = settled === wanted && wanted.length > 0 && !read.isPlaceholderData
  return { read, settled, current, answer: current ? read.data : undefined }
}

/** The meaning a typed name already has, when it has one, and whether it is a genre's name. */
function useTypedName(list: GenreListView, typed: string) {
  const { answer } = useTypedSearch(list.library ?? '', typed)
  const exact = answer?.exact_token
    ? (answer.names.find((name) => name.token === answer.exact_token) ??
      list.names.find((name) => name.token === answer.exact_token))
    : undefined
  return {
    genre: answer?.exact_genre_id ?? null,
    known: exact && exact.meaning.kind !== 'unknown' ? exact : undefined,
  }
}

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

function NameWorks({ name, total, list }: { name: OpenName; total: number; list: GenreWork[] }) {
  if (!total) return null
  return (
    <div className="genres-works">
      <p className="genres-note">
        <Isolates text={copy.heldBy(name.name)} />
      </p>
      <ol className="names-work-list">
        {list.slice(0, 4).map((work) => (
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
      {total > 4 ? <p className="genres-note">{copy.moreWorks(total - 4)}</p> : null}
    </div>
  )
}

function NameDetail({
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
  const selfGenre =
    name.meaning.kind === 'genres' &&
    genreNames(list, name.meaning.genres).some((genre) => fold(genre) === fold(name.name))
  return (
    <>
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
      {name.mine && !changing && holding > 0 && name.meaning.kind !== 'unknown' && !selfGenre ? (
        <p className="genres-note genres-held-note">
          <Isolates text={copy.stillHeld(holding, name.name)} />
        </p>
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
            aria-disabled={change.busy || undefined}
            onClick={() =>
              void change
                .send({ change: 'undo_name', name_token: name.token })
                .then((done) => done && focusPicker())
            }
          >
            {copy.undo}
          </Button>
          <Button
            type="button"
            onClick={() => {
              change.clear()
              setChanging(true)
              focusPicker()
            }}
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
      <NameWorks name={name} total={holding} list={held.data ? [...held.data.works] : []} />
    </>
  )
}

// ---------------------------------------------------------------- a genre

/** A typed name for a genre: Enter adds it, and the live note says what it is now. */
function AddName({ genre, list }: { genre: GenreRow; list: GenreListView }) {
  const id = useId()
  const [typed, setTyped] = useState('')
  const change = useGenreChange(list)
  const typedName = typed.trim()
  const { genre: exactGenre, known } = useTypedName(list, typedName)
  const here = known?.meaning.kind === 'genres' && known.meaning.genres.includes(genre.id)
  const inputRef = useRef<HTMLInputElement>(null)
  // The note and its Move button go once the name is added, so focus returns
  // to the field for the next name.
  const added = () => {
    setTyped('')
    focusSoon(() => inputRef.current)
  }
  const put = async (replace: boolean) => {
    if (!typedName || exactGenre) return
    if (here) return setTyped('')
    if (await change.send({ change: 'map_name', name: typedName, genres: [genre.id], replace }))
      added()
  }
  return (
    <form
      className="genres-inline-form"
      onSubmit={(event) => {
        event.preventDefault()
        if (!known || here) void put(false)
      }}
    >
      <label className="sr-only" htmlFor={id}>
        {copy.addName}
      </label>
      <input
        ref={inputRef}
        id={id}
        dir="auto"
        autoComplete="off"
        placeholder={copy.addName}
        value={typed}
        onChange={(event) => {
          setTyped(event.target.value)
          change.clear()
        }}
      />
      <Button type="submit" aria-disabled={change.busy || undefined}>
        {copy.add}
      </Button>
      {exactGenre && typedName ? (
        <p className="genres-field-note" aria-live="polite">
          <Isolates text={copy.isGenre(typedName)} />
        </p>
      ) : known && !here ? (
        <p className="genres-field-note" aria-live="polite">
          <Isolates text={copy.taken(known.name, stateOf(list, known.meaning))} />{' '}
          <button type="button" onClick={() => void put(true)}>
            <Isolates text={copy.move(genre.name)} />
          </button>
        </p>
      ) : null}
      <ChangeFailure
        change={change}
        notSaved={copy.notSaved(typedName)}
        typed={typedName}
        onRetry={() => void change.retry().then((done) => done && added())}
      />
    </form>
  )
}

function GenreDetail({
  genre,
  list,
  titleRef,
  titleId,
  onName,
  onGone,
}: {
  genre: GenreRow
  list: GenreListView
  titleRef: RefObject<HTMLHeadingElement | null>
  titleId: string
  onName: (token: string) => void
  onGone: () => void
}) {
  const id = useId()
  const change = useGenreChange(list)
  const [mode, setMode] = useState<'view' | 'rename' | 'remove'>('view')
  const [draft, setDraft] = useState(genre.name)
  const renameRef = useRef<HTMLButtonElement>(null)
  const removeRef = useRef<HTMLButtonElement>(null)
  const inputRef = useRef<HTMLInputElement>(null)
  const confirmRef = useRef<HTMLDivElement>(null)
  const draftName = draft.trim()
  const { genre: exactGenre } = useTypedName(list, mode === 'rename' ? draftName : '')
  const taken = exactGenre !== null && exactGenre !== genre.id
  const held = list.names.filter(
    (name) =>
      name.meaning.kind === 'genres' &&
      name.meaning.genres.includes(genre.id) &&
      fold(name.name) !== fold(genre.name),
  )
  const only = held.filter(
    (name) => name.meaning.kind === 'genres' && name.meaning.genres.length === 1,
  ).length
  useEffect(() => {
    if (mode === 'rename') {
      inputRef.current?.focus()
      inputRef.current?.select()
    } else if (mode === 'remove') confirmRef.current?.focus()
  }, [mode])
  const focusTo = (to: 'rename' | 'remove' | 'title') =>
    focusSoon(() =>
      to === 'rename' ? renameRef.current : to === 'remove' ? removeRef.current : titleRef.current,
    )
  const leave = (to: 'rename' | 'remove') => {
    change.clear()
    setMode('view')
    focusTo(to)
  }
  const rename = async () => {
    if (!draftName || taken) return
    if (draftName === genre.name) return leave('rename')
    if (await change.send({ change: 'rename_genre', genre_id: genre.id, name: draftName })) {
      setMode('view')
      focusTo('title')
    }
  }
  const remove = async () => {
    if (await change.send({ change: 'remove_genre', genre_id: genre.id })) {
      setMode('view')
      if (genre.state === 'added') onGone()
      else focusTo('title')
    }
  }
  const undo = async () => {
    if (await change.send({ change: 'undo_genre', genre_id: genre.id })) focusTo('title')
  }
  const escape = (event: KeyboardEvent, to: 'rename' | 'remove') => {
    if (event.key !== 'Escape') return
    event.preventDefault()
    leave(to)
  }
  return (
    <div className="genres-editor">
      <div className="genres-editor-head">
        <h2 className="genres-title" id={titleId} ref={titleRef} tabIndex={-1}>
          <bdi>{genre.name}</bdi> {genrePill(genre)}
        </h2>
        <p className="genres-note">
          <Isolates
            text={[
              works(genre.works),
              genre.state === 'renamed' && genre.starter_name !== null
                ? copy.starterGenre(genre.starter_name)
                : '',
            ]
              .filter(Boolean)
              .join(' · ')}
          />
        </p>
        {mode === 'rename' ? (
          <form
            className="genres-inline-form"
            onSubmit={(event) => {
              event.preventDefault()
              void rename()
            }}
            onKeyDown={(event) => escape(event, 'rename')}
          >
            <label className="sr-only" htmlFor={`${id}-rename`}>
              {copy.genreName}
            </label>
            <input
              ref={inputRef}
              id={`${id}-rename`}
              dir="auto"
              autoComplete="off"
              value={draft}
              onChange={(event) => {
                setDraft(event.target.value)
                change.clear()
              }}
            />
            <Button type="submit" variant="primary" aria-disabled={change.busy || undefined}>
              {copy.save}
            </Button>
            <Button type="button" onClick={() => leave('rename')}>
              {copy.cancel}
            </Button>
            {taken && draftName ? (
              <p className="genres-field-note" aria-live="polite">
                <Isolates text={copy.isGenre(draftName)} />
              </p>
            ) : null}
            <ChangeFailure
              change={change}
              notSaved={copy.notChanged(genre.name)}
              typed={draftName}
              onRetry={() =>
                void change.retry().then((done) => {
                  if (!done) return
                  setMode('view')
                  focusTo('title')
                })
              }
            />
          </form>
        ) : mode === 'remove' ? (
          <div
            className="genres-confirm"
            role="group"
            aria-label={copy.removeGenre}
            tabIndex={-1}
            ref={confirmRef}
            onKeyDown={(event) => escape(event, 'remove')}
          >
            <p>
              <Isolates text={copy.removeAsk(genre.name, only)} />
            </p>
            <Button
              type="button"
              variant="danger"
              aria-disabled={change.busy || undefined}
              onClick={() => void remove()}
            >
              {copy.removeGenre}
            </Button>
            <Button type="button" onClick={() => leave('remove')}>
              {copy.cancel}
            </Button>
          </div>
        ) : (
          <div className="genres-answer-actions">
            {genre.state === 'removed' ? null : (
              <>
                <button
                  type="button"
                  className="button-secondary"
                  ref={renameRef}
                  onClick={() => {
                    change.clear()
                    setDraft(genre.name)
                    setMode('rename')
                  }}
                >
                  {copy.rename}
                </button>
                <button
                  type="button"
                  className="button-secondary"
                  ref={removeRef}
                  onClick={() => {
                    change.clear()
                    setMode('remove')
                  }}
                >
                  {copy.remove}
                </button>
              </>
            )}
            {genre.state === 'renamed' || genre.state === 'removed' ? (
              <Button
                type="button"
                aria-disabled={change.busy || undefined}
                onClick={() => void undo()}
              >
                {copy.undo}
              </Button>
            ) : null}
          </div>
        )}
        {mode === 'rename' ? null : (
          <ChangeFailure
            change={change}
            notSaved={copy.notChanged(genre.name)}
            onRetry={() =>
              void change.retry().then((done) => {
                if (!done) return
                setMode('view')
                if (mode === 'remove' && genre.state === 'added') onGone()
                else focusTo('title')
              })
            }
          />
        )}
      </div>
      {genre.state === 'removed' ? null : (
        <>
          <GenreNames
            genre={genre}
            list={list}
            held={held}
            onName={onName}
            onChanged={() => focusTo('title')}
          />
          <AddName genre={genre} list={list} />
        </>
      )}
    </div>
  )
}

function GenreNames({
  genre,
  list,
  held,
  onName,
  onChanged,
}: {
  genre: GenreRow
  list: GenreListView
  held: readonly GenreName[]
  onName: (token: string) => void
  /** A row's own button goes with its row, so focus moves to the genre's heading. */
  onChanged: () => void
}) {
  const change = useGenreChange(list)
  const [failed, setFailed] = useState<string>()
  if (!held.length)
    return (
      <p className="genres-note">
        <Isolates text={copy.noNames(genre.name)} />
      </p>
    )
  return (
    <>
      <ul className="genres-names" aria-label={copy.namesOf(genre.name)}>
        {held.map((name) => {
          const others =
            name.meaning.kind === 'genres'
              ? name.meaning.genres.filter((other) => other !== genre.id)
              : []
          return (
            <li key={name.token}>
              <span className="genres-name-text">
                <button
                  type="button"
                  className="genres-name-open"
                  onClick={() => onName(name.token)}
                >
                  <bdi>{name.name}</bdi>
                </button>
                <small>
                  <Isolates
                    text={[
                      works(name.works),
                      others.length ? copy.alsoMeans(genreNames(list, others).map(isolated)) : '',
                    ]
                      .filter(Boolean)
                      .join(' · ')}
                  />
                </small>
              </span>
              {name.mine ? <StatusPill tone="accent">{copy.yours}</StatusPill> : null}
              <button
                type="button"
                className="genres-name-action"
                aria-label={`${name.mine ? copy.undo : copy.remove} ${name.name}`}
                aria-disabled={change.busy || undefined}
                onClick={() => {
                  setFailed(name.name)
                  void change
                    .send(
                      name.mine
                        ? { change: 'undo_name', name_token: name.token }
                        : { change: 'make_unknown', name_token: name.token },
                    )
                    .then((done) => done && onChanged())
                }}
              >
                {name.mine ? copy.undo : copy.remove}
              </button>
            </li>
          )
        })}
      </ul>
      <ChangeFailure
        change={change}
        notSaved={copy.notSaved(failed ?? '')}
        onRetry={() => void change.retry().then((done) => done && onChanged())}
      />
    </>
  )
}

function NewGenre({
  list,
  titleRef,
  titleId,
  onAdded,
}: {
  list: GenreListView
  titleRef: RefObject<HTMLHeadingElement | null>
  titleId: string
  onAdded: (name: string) => void
}) {
  const id = useId()
  const [typed, setTyped] = useState('')
  const change = useGenreChange(list)
  const name = typed.trim()
  const { genre: exactGenre, known } = useTypedName(list, name)
  const add = async () => {
    if (!name || exactGenre) return
    if (await change.send({ change: 'add_genre', name })) onAdded(name)
  }
  return (
    <>
      <h2 className="genres-title" id={titleId} ref={titleRef} tabIndex={-1}>
        {copy.addGenre}
      </h2>
      <form
        className="genres-inline-form"
        onSubmit={(event) => {
          event.preventDefault()
          void add()
        }}
      >
        <label className="sr-only" htmlFor={id}>
          {copy.genreName}
        </label>
        <input
          id={id}
          dir="auto"
          autoComplete="off"
          placeholder={copy.genreName}
          value={typed}
          onChange={(event) => {
            setTyped(event.target.value)
            change.clear()
          }}
        />
        <Button type="submit" variant="primary" aria-disabled={change.busy || undefined}>
          {copy.add}
        </Button>
        {exactGenre && name ? (
          <p className="genres-field-note" aria-live="polite">
            <Isolates text={copy.isGenre(name)} />
          </p>
        ) : known ? (
          <p className="genres-field-note" aria-live="polite">
            <Isolates text={copy.taken(known.name, stateOf(list, known.meaning))} />
          </p>
        ) : null}
        <ChangeFailure
          change={change}
          notSaved={copy.notChanged(name)}
          typed={name}
          onRetry={() => void change.retry().then((done) => done && onAdded(name))}
        />
      </form>
    </>
  )
}

function ReasonDetail({
  reason,
  list,
  titleRef,
  titleId,
  onName,
}: {
  reason: GenreReason
  list: GenreListView
  titleRef: RefObject<HTMLHeadingElement | null>
  titleId: string
  onName: (token: string) => void
}) {
  const held = list.names.filter(
    (name) => name.meaning.kind === 'left_out' && name.meaning.reason === reason,
  )
  return (
    <>
      <h2 className="genres-title" id={titleId} ref={titleRef} tabIndex={-1}>
        {copy.reasonHeading(reason)}
      </h2>
      <ul className="genres-names" aria-label={copy.reasonHeading(reason)}>
        {held.map((name) => (
          <li key={name.token}>
            <span className="genres-name-text">
              <button type="button" className="genres-name-open" onClick={() => onName(name.token)}>
                <bdi>{name.name}</bdi>
              </button>
              <small>{works(name.works)}</small>
            </span>
            {name.mine ? <StatusPill tone="accent">{copy.yours}</StatusPill> : null}
          </li>
        ))}
      </ul>
    </>
  )
}

// ---------------------------------------------------------------- the view

const heading = (
  <header className="library-header">
    <div className="library-title">
      <h1 data-route-focus tabIndex={-1}>
        Library
      </h1>
      <LibraryViewSwitch view="genres" />
    </div>
  </header>
)

/** The view, with the one change in progress shared by every control set. */
export default function GenresView() {
  const [active, claim] = useState('')
  const home = useRef<() => HTMLElement | null>(() => null)
  return (
    <ChangeOwner.Provider value={{ active, claim, home }}>
      <GenresPage />
    </ChangeOwner.Provider>
  )
}

function GenresPage() {
  const search = libraryRoute.useSearch()
  const navigate = useNavigate({ from: '/library' })
  const { http } = useReviewContext()
  const client = useQueryClient()
  const noLibraryConnected = usePreparation().data?.libraries.length === 0
  const phone = useSyncExternalStore(subscribePhone, isPhone, () => false)
  const id = useId()
  // Another library's list stays on screen while it reads, so the picker that
  // asked for it keeps focus.
  const read = useRetainedQuery({
    queryKey: ['genres', 'list', search.library ?? ''] as const,
    queryFn: (context) =>
      http.getGenreList(search.library, context.signal, queryWorkClass(context)),
    retry: false,
  })
  const list = read.data
  const library = list?.library ?? ''
  // Until the chosen library's list reads, the one on screen is another
  // library's: nothing in it opens or changes, so no change goes to it.
  const switchingLibrary =
    search.library === undefined ? read.isPlaceholderData : search.library !== library
  const opened = list && switchingLibrary ? undefined : search.open
  const open = parseOpen(opened)

  // Unknown names past the first page, read as Show more asks for them; a new
  // revision or library starts again from the list's own page.
  const [pages, setPages] = useState<{
    at: string
    names: GenreUnknownName[]
    cursor: string | null
  }>()
  const at = list ? `${library}\u0000${String(list.revision)}` : ''
  const extra = pages?.at === at ? pages : undefined
  const unknown = list ? [...list.unknown.names, ...(extra?.names ?? [])] : []
  const unknownCursor = extra ? extra.cursor : (list?.unknown.cursor ?? null)
  const [shownUnknown, setShownUnknown] = useState({ at: '', count: 5 })
  const shownCount = shownUnknown.at === at ? shownUnknown.count : 5
  const [moreFailed, setMoreFailed] = useState(false)
  const retryRef = useRef<HTMLButtonElement>(null)

  const [q, setQ] = useState('')
  const searchInput = useRef<HTMLInputElement>(null)
  const found = useTypedSearch(library, q)
  const needle = q.trim()

  // Opening a row moves focus to the detail's heading; leaving it, by All
  // genres or Back, returns focus to its row, or to the list's heading.
  const titleRef = useRef<HTMLHeadingElement>(null)
  const listTitle = useRef<HTMLHeadingElement>(null)
  const rows = useRef(new Map<string, HTMLButtonElement>())
  const { home: homeRef } = useContext(ChangeOwner)
  useEffect(() => {
    homeRef.current = () => titleRef.current ?? listTitle.current
  }, [homeRef])
  const shown = useRef(opened)
  // A library switch closes what was open, but focus stays on the picker.
  const switching = useRef(false)
  useEffect(() => {
    const before = shown.current
    shown.current = opened
    const switched = switching.current
    switching.current = false
    if (before === opened || switched) return
    if (opened !== undefined) titleRef.current?.focus()
    else if (before !== undefined) (rows.current.get(before) ?? listTitle.current)?.focus()
  }, [opened])

  const go = (next: Open | undefined, replace = false) =>
    navigate({
      search: {
        lens: search.lens,
        view: 'genres',
        ...(list && list.libraries.length > 1 && library ? { library } : {}),
        ...(next ? { open: openValue(next) } : {}),
      },
      replace,
      resetScroll: false,
    })
  // The name last opened from a search, which stays open once the search
  // no longer lists it.
  const [opener, setOpener] = useState<{ at: string; token: string; name: string }>()

  if (noLibraryConnected || list?.library === null)
    return (
      <div className="library-page variant-m-workspace names-page genres-page">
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
  if (!list)
    return (
      <div className="library-page variant-m-workspace names-page genres-page">
        {heading}
        {read.isError ? (
          <div className="covers-failure" role="alert">
            <p>{copy.failed}</p>
            <button
              type="button"
              ref={retryRef}
              onClick={() =>
                // The list's heading once it reads, or Try again once more.
                void read
                  .refetch()
                  .then((again) =>
                    focusSoon(() => (again.isError ? retryRef.current : listTitle.current)),
                  )
              }
            >
              {copy.retry}
            </button>
          </div>
        ) : (
          <p role="status">{copy.loading}</p>
        )}
      </div>
    )

  const knownName = (token: string): OpenName | undefined => {
    const listed = list.names.find((name) => name.token === token)
    const pending = unknown.find((name) => name.token === token)
    if (listed)
      return { ...listed, ...(pending ? { held: pending.held, offered: pending.offered } : {}) }
    if (pending) return { ...pending, meaning: { kind: 'unknown' }, starter: null, mine: false }
    const searched = found.read.data?.names.find((name) => name.token === token)
    if (searched) return { ...searched, starter: null }
    // The list names every name it knows, so one it does not name is unknown.
    return opener?.at === library && opener.token === token && !isGenreName(list, opener.name)
      ? { token, name: opener.name, meaning: { kind: 'unknown' }, starter: null, mine: false }
      : undefined
  }
  const choose = (next: Open) => {
    if (switchingLibrary) return
    const name = next.kind === 'name' ? knownName(next.token)?.name : undefined
    if (next.kind === 'name' && name !== undefined)
      setOpener({ at: library, token: next.token, name })
    void go(next, !isPhone())
  }
  const openName = open?.kind === 'name' ? knownName(open.token) : undefined
  const openGenre =
    open?.kind === 'genre' ? list.genres.find((genre) => genre.id === open.id) : undefined
  const openReason =
    open?.kind === 'left' &&
    list.names.some(
      (name) => name.meaning.kind === 'left_out' && name.meaning.reason === open.reason,
    )
      ? open.reason
      : undefined
  const detail = openName ?? openGenre ?? openReason ?? (open?.kind === 'new' ? open : undefined)

  const genresShown = list.genres.slice().sort((a, b) => a.name.localeCompare(b.name, 'en'))
  const reasons = reasonOrder
    .map((reason) => ({
      reason,
      count: list.names.filter(
        (name) => name.meaning.kind === 'left_out' && name.meaning.reason === reason,
      ).length,
    }))
    .filter((row) => row.count > 0)
  const next = unknown.find((name) => name.token !== openName?.token)

  // The row that stands for what is open: itself, or for an open name not
  // listed as unknown, the genre or reason it sits under.
  const current = (key: string) => {
    if (!open) return false
    if (openValue(open) === key) return true
    if (!openName || needle) return false
    const meaning = openName.meaning
    return meaning.kind === 'genres'
      ? key === `genre:${meaning.genres[0] ?? ''}`
      : meaning.kind === 'left_out'
        ? key === `left:${meaning.reason}`
        : false
  }
  const row = (target: Open, head: ReactNode, sub: string) => {
    const key = openValue(target)
    return (
      <li key={key} className={current(key) ? 'is-current' : undefined}>
        <button
          type="button"
          ref={(node) => {
            if (node) rows.current.set(key, node)
            else rows.current.delete(key)
          }}
          aria-current={current(key) ? 'true' : undefined}
          onClick={() => choose(target)}
        >
          <span className="names-row-form">{head}</span>
          <span className="names-row-works">{sub}</span>
        </button>
      </li>
    )
  }
  const genreRow = (genre: GenreRow) =>
    row(
      { kind: 'genre', id: genre.id },
      <>
        <bdi>{genre.name}</bdi>
        {genre.state === 'starter' ? null : <> {genrePill(genre)}</>}
      </>,
      works(genre.works),
    )
  const group = (label: string, count: number, action?: ReactNode) => (
    <div className="genres-group">
      <h3>{label}</h3>
      <span>{number(count)}</span>
      {action}
    </div>
  )
  const remaining = list.unknown.total - shownCount
  const reveal = Math.min(Math.max(remaining, 0), 100)
  const showMore = async () => {
    if (switchingLibrary) return
    setMoreFailed(false)
    let loaded = unknown
    if (unknown.length - shownCount < reveal && unknownCursor) {
      try {
        const page = await http.getGenreUnknown({ library, cursor: unknownCursor })
        setPages({ at, names: [...(extra?.names ?? []), ...page.names], cursor: page.cursor })
        loaded = [...unknown, ...page.names]
      } catch (error) {
        if (error instanceof ApiError && error.code === 'genre_list_changed') void read.refetch()
        else setMoreFailed(true)
        return
      }
    }
    setShownUnknown({ at, count: shownCount + reveal })
    // The first row shown now, so the next Tab goes on through the new rows.
    const first = loaded[shownCount]
    if (first) focusSoon(() => rows.current.get(`name:${first.token}`))
  }
  const openAdded = (name: string) => {
    // The list read again after the change: the genre just added.
    const added = client
      .getQueryData<GenreListView>(['genres', 'list', search.library ?? ''])
      ?.genres.find((genre) => fold(genre.name) === fold(name))
    void go(added ? { kind: 'genre', id: added.id } : undefined, true)
  }
  const results = needle ? found.read.data : undefined
  const foundGenres = results
    ? genresShown.filter((genre) => results.genres.includes(genre.id))
    : []

  return (
    <div className="library-page variant-m-workspace names-page genres-page">
      {heading}
      <div className={`library-workspace names-compare${detail ? ' has-selection' : ''}`}>
        <section
          className="library-works names-side"
          aria-labelledby={`${id}-title`}
          aria-busy={switchingLibrary || undefined}
        >
          <div className="genres-heading">
            <div className="library-works-heading">
              <h2 id={`${id}-title`} ref={listTitle} tabIndex={-1}>
                {copy.heading}
              </h2>
              <span>{copy.unknownCount(list.unknown.total)}</span>
            </div>
            {list.libraries.length > 1 ? (
              <div className="genres-library">
                <Dropdown
                  ariaLabel={copy.library}
                  compact
                  value={search.library ?? library}
                  options={list.libraries.map((item) => ({
                    value: item.library,
                    label: item.label,
                  }))}
                  onChange={(value) => {
                    switching.current = search.open !== undefined
                    void navigate({
                      search: { lens: search.lens, view: 'genres', library: value },
                      resetScroll: false,
                    })
                  }}
                />
              </div>
            ) : null}
          </div>
          <ListSearch
            id={`${id}-search`}
            label={copy.search}
            placeholder={`${copy.search}…`}
            value={q}
            onChange={setQ}
            onSubmit={(event) => event.preventDefault()}
            inputRef={searchInput}
          />
          {needle ? (
            results === undefined ? (
              found.read.isError ? (
                <div className="covers-failure" role="alert">
                  <p>{copy.failed}</p>
                  <button
                    type="button"
                    onClick={() =>
                      // Try again goes with the failure, so focus returns to the field.
                      void found.read.refetch().then((again) => {
                        if (!again.isError) focusSoon(() => searchInput.current)
                      })
                    }
                  >
                    {copy.retry}
                  </button>
                </div>
              ) : null
            ) : foundGenres.length + results.names.length ? (
              <div aria-busy={!found.current || undefined}>
                {foundGenres.length ? (
                  <>
                    {group(copy.genres, foundGenres.length)}
                    <ol className="names-list" aria-label={copy.genres}>
                      {foundGenres.map(genreRow)}
                    </ol>
                  </>
                ) : null}
                {results.names.length ? (
                  <>
                    {group(copy.names, results.names_total)}
                    <ol className="names-list" aria-label={copy.names}>
                      {results.names.map((name) =>
                        row(
                          { kind: 'name', token: name.token },
                          <bdi>{name.name}</bdi>,
                          stateOf(list, name.meaning),
                        ),
                      )}
                    </ol>
                  </>
                ) : null}
              </div>
            ) : (
              <p className="covers-empty">
                <Isolates text={copy.noMatch(found.settled)} />{' '}
                <button
                  type="button"
                  onClick={() => {
                    setQ('')
                    searchInput.current?.focus()
                  }}
                >
                  {copy.clear}
                </button>
              </p>
            )
          ) : (
            <>
              {list.unknown.total ? (
                <>
                  {group(copy.unknown, list.unknown.total)}
                  <ol className="names-list" aria-label={copy.unknown}>
                    {unknown
                      .slice(0, shownCount)
                      .map((name) =>
                        row(
                          { kind: 'name', token: name.token },
                          <bdi>{name.name}</bdi>,
                          works(name.held + name.offered),
                        ),
                      )}
                  </ol>
                  {reveal > 0 ? (
                    <button
                      type="button"
                      className="genres-group-action genres-more"
                      onClick={() => void showMore()}
                    >
                      {copy.more(reveal)}
                    </button>
                  ) : null}
                  {moreFailed ? (
                    <div className="covers-failure" role="alert">
                      <p>{copy.failed}</p>
                      <button type="button" onClick={() => void showMore()}>
                        {copy.retry}
                      </button>
                    </div>
                  ) : null}
                </>
              ) : null}
              {group(
                copy.genres,
                liveGenres(list).length,
                <button
                  type="button"
                  className="genres-group-action"
                  ref={(node) => {
                    if (node) rows.current.set('new', node)
                    else rows.current.delete('new')
                  }}
                  onClick={() => choose({ kind: 'new' })}
                >
                  {copy.addGenre}
                </button>,
              )}
              <ol className="names-list" aria-label={copy.genres}>
                {genresShown.map(genreRow)}
              </ol>
              {reasons.length ? (
                <>
                  {group(
                    copy.leftOut,
                    reasons.reduce((n, item) => n + item.count, 0),
                  )}
                  <ol className="names-list" aria-label={copy.leftOut}>
                    {reasons.map((item) =>
                      row(
                        { kind: 'left', reason: item.reason },
                        reasonNames[item.reason],
                        names(item.count),
                      ),
                    )}
                  </ol>
                </>
              ) : null}
            </>
          )}
        </section>
        <div className="workspace-detail">
          {detail ? (
            <section className="names-detail genres-detail" aria-labelledby={`${id}-detail`}>
              <button type="button" className="names-back" onClick={() => void go(undefined)}>
                {copy.back}
              </button>
              {openName ? (
                <NameDetail
                  key={openName.token}
                  name={openName}
                  list={list}
                  titleRef={titleRef}
                  titleId={`${id}-detail`}
                  next={next ? () => choose({ kind: 'name', token: next.token }) : undefined}
                  onAdded={openAdded}
                />
              ) : openGenre ? (
                <GenreDetail
                  key={openGenre.id}
                  genre={openGenre}
                  list={list}
                  titleRef={titleRef}
                  titleId={`${id}-detail`}
                  onName={(token) => choose({ kind: 'name', token })}
                  onGone={() => void go(undefined, true)}
                />
              ) : openReason ? (
                <ReasonDetail
                  key={openReason}
                  reason={openReason}
                  list={list}
                  titleRef={titleRef}
                  titleId={`${id}-detail`}
                  onName={(token) => choose({ kind: 'name', token })}
                />
              ) : (
                <NewGenre
                  list={list}
                  titleRef={titleRef}
                  titleId={`${id}-detail`}
                  onAdded={openAdded}
                />
              )}
            </section>
          ) : phone ? null : (
            <p className="names-choose">{copy.choose}</p>
          )}
        </div>
      </div>
    </div>
  )
}
