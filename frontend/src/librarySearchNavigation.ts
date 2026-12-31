// The Library search box, in Works and Duplicates, and the Attention toggle's
// URL moves: the typed text kept locally so each keystroke paints, and the
// bounded, generation-guarded navigations that commit it. Moved out of the
// Library route under the route-size rule (#1903).
import type { UseNavigateResult } from '@tanstack/react-router'
import { useCallback, useEffect, useRef, useState } from 'react'
import type { RefObject, SyntheticEvent } from 'react'

import type { AttentionScope } from './attentionQueue'
import { librarySearchIdentity } from './libraryPreparation'

const searchNavigationDelay = 150

export const useLibrarySearchNavigation = ({
  urlQuery,
  searchIdentity,
  navigate,
  revealWorkspace,
  dropOnSearch = [],
}: {
  /** The URL's query text. */
  urlQuery: string
  searchIdentity: string
  navigate: UseNavigateResult<'/library'>
  /** Whether the next selection reveals the compact workspace instead of resetting scroll. */
  revealWorkspace: RefObject<boolean>
  /** Address fields a new search clears beside the page, as Covers' open book (#2194). */
  dropOnSearch?: readonly string[]
}) => {
  const pendingSearchQuery = useRef<{
    q: string | null
    attention?: boolean
    clearFilters?: boolean
    filter?: { key: keyof AttentionScope; value: string }
  } | null>(null)
  const searchNavigation = useRef<Promise<void> | null>(null)
  const searchCommitTimer = useRef<number | null>(null)
  const searchGeneration = useRef(0)
  const observedSearchIdentity = useRef(searchIdentity)
  const expectedSearchIdentity = useRef<string | null>(null)
  const automaticSelectionIdentity = useRef<string | null>(null)
  // Where focus was when the owner asked for the search that is on its way.
  // Library's route-ready focus leaves alone a control the owner moved to
  // while the debounce ran, and still moves on from this one (#2287).
  const searchRequestedFromRef = useRef<Element | null>(null)
  // The URL owns the query. This holds only the exact characters typed since the
  // last URL move, so a trailing space survives the round trip; the moment the
  // URL says something this echo does not, the URL wins — which is what makes
  // Back, Forward and a deep link reseed the box instead of fighting it.
  const [typedQuery, setTypedQuery] = useState({ echo: urlQuery, text: urlQuery })
  const [searchPending, setSearchPending] = useState(false)
  const queryText = searchPending || typedQuery.echo === urlQuery ? typedQuery.text : urlQuery
  const invalidateSearch = useCallback(() => {
    ++searchGeneration.current
    pendingSearchQuery.current = null
    expectedSearchIdentity.current = null
    searchRequestedFromRef.current = null
    if (searchCommitTimer.current !== null) {
      window.clearTimeout(searchCommitTimer.current)
      searchCommitTimer.current = null
    }
  }, [])
  useEffect(() => {
    if (observedSearchIdentity.current === searchIdentity) return
    observedSearchIdentity.current = searchIdentity
    const automatic = automaticSelectionIdentity.current
    automaticSelectionIdentity.current = null
    if (expectedSearchIdentity.current === searchIdentity) {
      expectedSearchIdentity.current = null
      return
    }
    // The wide screen's own first selection, landing just after the owner
    // pressed Attention, leaves that press on its way. A selection the owner
    // makes, Back and Forward still cancel it, and a typed draft still yields.
    if (!searchPending && automatic === searchIdentity) return
    invalidateSearch()
    setSearchPending(false)
  }, [invalidateSearch, searchIdentity, searchPending])
  useEffect(() => {
    return () => {
      invalidateSearch()
    }
  }, [invalidateSearch])
  // Progressive filtering keeps the typed text local so each keystroke paints.
  // A short bounded delay avoids loading an obsolete clear before the next
  // typed value; the URL remains the owner after the committed replacement.
  const scheduleSearchNavigation = (delay = searchNavigationDelay) => {
    if (searchCommitTimer.current !== null) window.clearTimeout(searchCommitTimer.current)
    searchCommitTimer.current = window.setTimeout(() => {
      searchCommitTimer.current = null
      if (searchNavigation.current !== null || pendingSearchQuery.current === null) return
      const generation = searchGeneration.current
      const drain = async () => {
        try {
          while (generation === searchGeneration.current && pendingSearchQuery.current !== null) {
            const pending = pendingSearchQuery.current
            pendingSearchQuery.current = null
            await navigate({
              replace: pending.attention === undefined,
              resetScroll: !revealWorkspace.current,
              search: (current) => {
                if (generation !== searchGeneration.current) return current
                const next = { ...current }
                if (pending.q !== null) {
                  delete next.cursor
                  delete next.attentionCursor
                  delete next.page
                  for (const field of dropOnSearch) Reflect.deleteProperty(next, field)
                  if (pending.q) next.q = pending.q
                  else delete next.q
                }
                if (pending.clearFilters) {
                  delete next.attentionLibrary
                  delete next.attentionField
                  delete next.attentionReason
                }
                if (pending.filter) {
                  if (pending.filter.value) next[pending.filter.key] = pending.filter.value
                  else Reflect.deleteProperty(next, pending.filter.key)
                }
                if (pending.attention !== undefined) delete next.attentionDetail
                if (pending.attention === true) next.attention = 'open'
                else if (pending.attention === false) delete next.attention
                expectedSearchIdentity.current = librarySearchIdentity(next)
                // An address that does not change readies no route, so
                // nothing would read where this search was asked from.
                if (expectedSearchIdentity.current === librarySearchIdentity(current))
                  searchRequestedFromRef.current = null
                return next
              },
            })
          }
        } catch {
          // A later owner edit may start a fresh drain; a failed read navigation
          // is never retried without that new intent.
        } finally {
          searchNavigation.current = null
          if (generation === searchGeneration.current) {
            expectedSearchIdentity.current = null
            if (pendingSearchQuery.current !== null) scheduleSearchNavigation()
            else setSearchPending(false)
          } else if (pendingSearchQuery.current !== null) {
            scheduleSearchNavigation()
          }
        }
      }
      searchNavigation.current = drain()
    }, delay)
  }
  const runSearch = (value: string, clearFilters = false) => {
    const q = value.trim()
    searchRequestedFromRef.current = document.activeElement
    setTypedQuery({ echo: q, text: value })
    setSearchPending(true)
    // A clear outlasts what is typed before it lands, and takes any filter
    // chosen before it.
    const pending = { ...pendingSearchQuery.current }
    if (clearFilters) delete pending.filter
    pendingSearchQuery.current = {
      ...pending,
      q,
      clearFilters: clearFilters || Boolean(pending.clearFilters),
    }
    scheduleSearchNavigation()
  }
  /** Opens or closes the Attention rail, committing any typed query with it. */
  const changeAttentionSearch = (open: boolean) => {
    searchRequestedFromRef.current = document.activeElement
    pendingSearchQuery.current = {
      q: searchPending ? queryText.trim() : null,
      clearFilters: pendingSearchQuery.current?.clearFilters ?? false,
      attention: open,
    }
    scheduleSearchNavigation(0)
  }
  const changeAttentionFilter = (key: keyof AttentionScope, value: string) => {
    searchRequestedFromRef.current = document.activeElement
    pendingSearchQuery.current = {
      q: searchPending ? queryText.trim() : null,
      clearFilters: pendingSearchQuery.current?.clearFilters ?? false,
      filter: { key, value },
    }
    scheduleSearchNavigation(0)
  }
  const submitSearch = (event: SyntheticEvent<HTMLFormElement, SubmitEvent>) => {
    event.preventDefault()
    runSearch(queryText)
  }
  /**
   * Whether a typed search has yet to reach the address, read when called:
   * an answer that arrives later sees the draft its render did not (#2241).
   */
  const searchDrafting = useCallback(
    () => pendingSearchQuery.current !== null || searchNavigation.current !== null,
    [],
  )
  /** Marks the URL a selection the page made itself, not the owner, is moving to. */
  const expectAutomaticSelection = useCallback((search: object) => {
    automaticSelectionIdentity.current = librarySearchIdentity(search)
  }, [])
  return {
    queryText,
    searchPending,
    runSearch,
    changeAttentionSearch,
    changeAttentionFilter,
    submitSearch,
    searchDrafting,
    expectAutomaticSelection,
    searchRequestedFromRef,
  }
}
