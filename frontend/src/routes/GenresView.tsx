import { useQueryClient } from '@tanstack/react-query'
import { Link, useNavigate, useRouterState } from '@tanstack/react-router'
import { useContext, useEffect, useId, useRef, useState, useSyncExternalStore } from 'react'
import type { KeyboardEvent, ReactNode, RefObject } from 'react'

import { ApiError } from '../api/http'
import type { GenreListView, GenreName, GenreReason, GenreRow, GenreUnknownName } from '../api/http'
import { Button } from '../components/Button'
import { Dropdown } from '../components/Dropdown'
import { Isolates } from '../components/Isolates'
import { LibraryViewSwitch } from '../components/LibraryViewSwitch'
import { ListSearch } from '../components/ListControls'
import { StatusPill } from '../components/StatusPill'
import {
  ChangeOwner,
  copy,
  focusSoon,
  fold,
  genreNames,
  liveGenres,
  names,
  number,
  reasonNames,
  reasonOrder,
  stateOf,
  useGenreChange,
  works,
} from '../genreList'
import type { OpenName } from '../genreList'
import { isolated } from '../labels'
import { queryWorkClass, useRetainedQuery, useRequiredQuery } from '../queryWork'
import { libraryRoute, usePreparation, useReviewContext } from '../router'
import { ChangeFailure } from './GenresChangeFailure'
import { NameDetail } from './GenresNameDetail'

declare module '@tanstack/history' {
  interface HistoryState {
    genreFilter?: { library: string; q: string }
  }
}

// Library's Genres view (#1347, ADR-0118): one library's genre list, with the
// names its works hold or its sources send that the list does not know first,
// and the open row beside the list. A change is a row in the list's ledger and
// writes nothing to any work. A listed name travels in the address and in
// requests only as the token the server issued for it, never as text.

const phoneQuery = '(max-width: 760px)'
const subscribePhone = (change: () => void) => {
  if (typeof window.matchMedia !== 'function') return () => undefined
  const media = window.matchMedia(phoneQuery)
  media.addEventListener('change', change)
  return () => media.removeEventListener('change', change)
}
const isPhone = () =>
  typeof window.matchMedia === 'function' && window.matchMedia(phoneQuery).matches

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

const genrePill = (genre: GenreRow) =>
  genre.state === 'removed' ? (
    <StatusPill tone="danger">{copy.removed}</StatusPill>
  ) : genre.state === 'added' ? (
    <StatusPill tone="accent">{copy.added}</StatusPill>
  ) : genre.state === 'renamed' ? (
    <StatusPill tone="accent">{copy.yours}</StatusPill>
  ) : null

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
      <p className="genres-note" id="genre-aliases">
        <Isolates text={copy.namesOf(isolated(genre.name))} />
      </p>
      <ul className="genres-names" aria-labelledby="genre-aliases">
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

  // Keep typed names in this tab's history entry, never in the URL.
  const filter = useRouterState({ select: (state) => state.location.state.genreFilter })
  const q = filter?.library === library ? filter.q : ''
  const setQ = (q: string) => {
    void navigate({
      search: (current) => current,
      state: (current) => ({ ...current, genreFilter: { library, q } }),
      replace: true,
      resetScroll: false,
    })
  }
  const searchInput = useRef<HTMLInputElement>(null)
  const found = useTypedSearch(library, q)
  const needle = q.trim()

  // Resolve a bookmarked unknown directly; never walk every intervening page.
  const missingToken =
    open?.kind === 'name' &&
    list &&
    !list.names.some((name) => name.token === open.token) &&
    !unknown.some((name) => name.token === open.token)
      ? open.token
      : undefined
  const resumed = useRequiredQuery({
    queryKey: ['genres', 'unknown-name', library, list?.revision, missingToken],
    queryFn: (context) =>
      http.getGenreUnknown(
        { library, name: missingToken ?? '' },
        context.signal,
        queryWorkClass(context),
      ),
    enabled: Boolean(library && missingToken && !switchingLibrary),
    retry: false,
  })

  // The name was read from another revision than the list on screen, so whether
  // it is still here waits for the list. Each such pair reads the list once.
  const apart =
    resumed.data && list && resumed.data.library === library
      ? resumed.data.revision !== list.revision
      : false
  const askedApart = useRef('')
  const refreshList = read.refetch
  useEffect(() => {
    if (!apart) return
    const pair = JSON.stringify([library, list?.revision, resumed.data?.revision])
    if (askedApart.current === pair) return
    askedApart.current = pair
    void refreshList()
  }, [apart, library, list?.revision, resumed.data?.revision, refreshList])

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
  // A row beyond the names read so far has no heading until its own read lands.
  const awaitingTitle = useRef(false)
  useEffect(() => {
    const before = shown.current
    shown.current = opened
    const switched = switching.current
    switching.current = false
    if (before === opened || switched) return
    awaitingTitle.current = opened !== undefined && titleRef.current === null
    if (opened !== undefined) titleRef.current?.focus()
    else if (before !== undefined) (rows.current.get(before) ?? listTitle.current)?.focus()
  }, [opened])
  useEffect(() => {
    if (!awaitingTitle.current || !titleRef.current) return
    awaitingTitle.current = false
    const at = document.activeElement
    // Focus the owner has since moved elsewhere stays there.
    if (at === null || at === document.body || at === rows.current.get(opened ?? ''))
      titleRef.current.focus()
  }, [opened, resumed.data])

  const go = (next: Open | undefined, replace = false) =>
    navigate({
      search: {
        lens: search.lens,
        view: 'genres',
        ...(list && list.libraries.length > 1 && library ? { library } : {}),
        ...(next ? { open: openValue(next) } : {}),
      },
      state: (current) => ({ ...current, genreFilter: { library, q } }),
      replace,
      resetScroll: false,
    })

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
    const pending =
      unknown.find((name) => name.token === token) ??
      (resumed.data?.library === library && resumed.data.revision === list.revision
        ? resumed.data.names.find((name) => name.token === token)
        : undefined)
    if (listed)
      return { ...listed, ...(pending ? { held: pending.held, offered: pending.offered } : {}) }
    if (pending) return { ...pending, meaning: { kind: 'unknown' }, starter: null, mine: false }
    if (missingToken === token) return undefined
    const searched = found.answer?.names.find((name) => name.token === token)
    if (searched) return { ...searched, starter: null }
    return undefined
  }
  const choose = (next: Open) => {
    if (switchingLibrary) return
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
      <div
        className={`library-workspace names-compare${detail || missingToken ? ' has-selection' : ''}`}
      >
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
          ) : missingToken ? (
            <div className="names-detail genres-detail">
              <button type="button" className="names-back" onClick={() => void go(undefined)}>
                {copy.back}
              </button>
              {resumed.isError || (apart && read.isError && !read.isFetching) ? (
                <div role="alert">
                  <p>{copy.failed}</p>
                  <button type="button" onClick={() => void (apart ? read : resumed).refetch()}>
                    {copy.retry}
                  </button>
                </div>
              ) : (
                <p role="status">
                  {resumed.isPending || apart
                    ? copy.loading
                    : 'This name is no longer in this library’s unknown names.'}
                </p>
              )}
            </div>
          ) : phone ? null : (
            <p className="names-choose">{copy.choose}</p>
          )}
        </div>
      </div>
    </div>
  )
}
