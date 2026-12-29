import { useQueryClient } from '@tanstack/react-query'
import type { QueryClient } from '@tanstack/react-query'
import { createContext, useContext, useId, useRef, useState } from 'react'

import { ApiError } from './api/http'
import type {
  GenreChange,
  GenreListView,
  GenreMeaning,
  GenreReason,
  GenreWork,
  LibrarySearch,
} from './api/http'
import { bookSearch } from './coverDecision'
import { isolated } from './labels'
import { boundedSearchName } from './libraryWork'
import { invalidateForegroundQueries } from './queryWork'
import { requestKey } from './reviewDecisionController'
import { useReviewContext } from './router'

// What Library → Genres (#1347) shares between the list and an open name:
// the words, a name's meaning as text, and the one change in progress.

export const number = (n: number) => n.toLocaleString('en-US')
export const works = (n: number) =>
  n === 0 ? 'No works' : `${number(n)} ${n === 1 ? 'work' : 'works'}`
export const names = (n: number) => `${number(n)} ${n === 1 ? 'name' : 'names'}`
export const both = (parts: readonly string[]) => parts.join(' and ')
// A name's key as near as the browser can read it; the server decides.
export const fold = (text: string) => text.trim().normalize('NFC').toLowerCase()

export const reasonOrder: readonly GenreReason[] = [
  'yours',
  'format',
  'too_broad',
  'says_nothing',
  'different_things',
  'subject',
  'place_language',
]
export const reasonNames: Record<GenreReason, string> = {
  yours: 'Left out by you',
  format: 'Format',
  too_broad: 'Too broad',
  says_nothing: 'Says nothing about the book',
  different_things: 'Means different things',
  subject: 'Subject',
  place_language: 'Place or language',
}
export const lowerReason = (reason: GenreReason) =>
  reasonNames[reason].charAt(0).toLowerCase() + reasonNames[reason].slice(1)

export const copy = {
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

/** One name as the detail shows it, from the list, an unknown page or a search. */
export interface OpenName {
  token: string
  name: string
  meaning: GenreMeaning
  starter: GenreMeaning | null
  mine: boolean
  held?: number
  offered?: number
}

export const liveGenres = (list: GenreListView) =>
  list.genres.filter((genre) => genre.state !== 'removed')
export const genreNames = (list: GenreListView, ids: readonly string[]) =>
  ids.map((id) => list.genres.find((genre) => genre.id === id)?.name ?? '')
export const stateOf = (list: GenreListView, meaning: GenreMeaning) =>
  meaning.kind === 'genres'
    ? `Means ${both(genreNames(list, meaning.genres))}`
    : meaning.kind === 'left_out'
      ? meaning.reason === 'yours'
        ? 'Left out'
        : `Left out: ${lowerReason(meaning.reason)}`
      : copy.isUnknown
export const isGenreName = (list: GenreListView, name: string) =>
  liveGenres(list).some((genre) => fold(genre.name) === fold(name))

/**
 * Focus moves once React has rendered what replaced the control that was
 * used: two timer turns, as `focusAfterRetry` waits.
 */
export const focusSoon = (target: () => HTMLElement | null | undefined) =>
  window.setTimeout(() => window.setTimeout(() => target()?.focus({ preventScroll: true })))

/** A work opens its review case when it has one, else its own Library row, as Names does. */
export const workSearch = (work: GenreWork): LibrarySearch =>
  work.review_case_id
    ? bookSearch(work.review_case_id)
    : { lens: 'all', q: boundedSearchName(work.title), work: work.work_id }

export type Failure =
  { kind: 'conflict' } | { kind: 'field'; text: string; taken?: string } | { kind: 'retry' }
export const failureOf = (error: unknown): Failure => {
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
export const ChangeOwner = createContext<{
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
 * The list changes this window has sent, per query client: how many were sent
 * and how many still await their answer. An apply that the list change stopped
 * says "in another window" only when this window sent none while it ran.
 */
const tallies = new WeakMap<QueryClient, { sent: number; open: number }>()
export const changesSentHere = (client: QueryClient) => {
  let tally = tallies.get(client)
  if (!tally) {
    tally = { sent: 0, open: 0 }
    tallies.set(client, tally)
  }
  return tally
}

/**
 * One change at a time to the list at the revision on screen. A retry sends
 * the same change under the same key, so a change that landed is replayed,
 * never made twice. Success waits for the list to be read again.
 */
export function useGenreChange(list: GenreListView) {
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
    const tally = changesSentHere(client)
    tally.sent += 1
    tally.open += 1
    try {
      await http.changeGenreList(attempt.change, attempt.key)
      last.current = null
      await invalidateForegroundQueries(client, { queryKey: ['genres'] })
      return true
    } catch (error) {
      setFailure(failureOf(error))
      return false
    } finally {
      tally.open -= 1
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
