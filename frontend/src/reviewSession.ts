import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import type { LibrarySearch, DecisionCommand } from './api/http'
import { matchesAttention, type useAttentionQueue } from './attentionQueue'
import { librarySearchIdentity } from './libraryPreparation'
import { useReviewContext } from './router'
import type { AttentionQueueItem } from './routes/AttentionRail'

export const questionKey = (item: { id: string; destination: string }) =>
  JSON.stringify([item.id, item.destination])
/** A question, and the search it was answered or skipped under. */
type Kept = AttentionQueueItem & { q: string | undefined }
interface Place {
  id: string
  destination: string
  attentionCursor: string | undefined
}

/** Ephemeral review bookkeeping; never a decision or a persisted preference. */
export const useReviewSession = (
  search: LibrarySearch,
  queue: ReturnType<typeof useAttentionQueue>,
  caseMoves: Readonly<Record<string, string>>,
  selectedDestination: string | undefined,
  select: (id: string, field: string, cursor: string | undefined) => Promise<void>,
) => {
  const { http } = useReviewContext()
  const commands = useRef(new Map<string, Kept>())
  useLayoutEffect(() => {
    if (search.attention !== 'open') commands.current.clear()
  }, [search.attention])
  const [open, setOpen] = useState(search.attention === 'open')
  const [skips, setSkips] = useState<readonly Kept[]>([])
  const [given, setGiven] = useState<readonly Kept[]>([])
  const [returnPlace, setReturnPlace] = useState<
    | (Place & { scope: string; inspected: Pick<Place, 'id' | 'destination'>; reached: boolean })
    | null
  >(null)
  const scope = JSON.stringify([
    search.q,
    search.attentionLibrary,
    search.attentionField,
    search.attentionReason,
  ])
  const { attention, loadedItems, attentionItems } = queue
  // An answer belongs to its work and field, so it follows the work to the case
  // that replaced its own.
  const now = (id: string): string => {
    const next = caseMoves[id]
    return next === undefined ? id : now(next)
  }
  const answers = given.map((item) => ({ ...item, id: now(item.id) }))
  // Only the server knows what a search matches, so under one a question counts
  // when it was met there. With no search, every question does.
  const inScope = (item: Kept) =>
    matchesAttention(item, search) && (!search.q || item.q === search.q)
  const scopedAnswers = answers.filter(inScope)
  const last = scopedAnswers.at(-1)
  // A move is recorded before the address follows it, so both sides follow it
  // here. A case still being read names no field yet, and a field that settled
  // out of the ribbon stays in the address: neither has been left.
  const at = (place: Pick<Place, 'id' | 'destination'>) =>
    search.preview !== undefined &&
    now(search.preview) === now(place.id) &&
    (selectedDestination === undefined ||
      [selectedDestination, search.field].includes(place.destination))
  // The way back stands until the owner leaves the answer it opened, or goes
  // anywhere but there.
  const inspecting = returnPlace !== null && at(returnPlace.inspected)
  if (
    returnPlace &&
    (returnPlace.scope !== scope || (!inspecting && (returnPlace.reached || !at(returnPlace))))
  )
    setReturnPlace(null)
  else if (inspecting && !returnPlace.reached) setReturnPlace({ ...returnPlace, reached: true })
  if (open !== (search.attention === 'open')) {
    setOpen(search.attention === 'open')
    if (search.attention !== 'open') {
      setSkips([])
      setGiven([])
      setReturnPlace(null)
    }
  }
  // Only a complete, successful current read can retire an absent skip. A
  // partial/failed read cannot prove that an outstanding question disappeared,
  // nor can a search, which may only have stopped matching it.
  const settled =
    attention.data !== undefined &&
    !attention.isFetching &&
    !attention.isError &&
    !attention.isPlaceholderData &&
    !attention.hasNextPage
  const successorReads = useRef({ stamp: '', reads: new Map<string, Promise<string | null>>() })
  useEffect(() => {
    if (!open || !settled) return
    const cancellation = new AbortController()
    const active = () => !cancellation.signal.aborted
    const stamp = `${scope}:${String(attention.dataUpdatedAt)}`
    if (successorReads.current.stamp !== stamp) successorReads.current = { stamp, reads: new Map() }
    const { reads } = successorReads.current
    const missing = skips.filter(
      (item) =>
        matchesAttention(item, search) &&
        (!search.q || item.q === search.q) &&
        !loadedItems.some((row) => questionKey(row) === questionKey(item)),
    )
    void (async () => {
      for (const item of missing) {
        if (!active()) return
        // One successor read at a time; fields on one work share its request.
        let read = reads.get(item.id)
        if (!read) {
          read = http.getCaseSuccessor(item.id)
          reads.set(item.id, read)
        }
        try {
          const successor = await read
          if (!active()) return
          const replacement = loadedItems.find(
            (row) => row.id === successor && row.destination === item.destination,
          )
          if (!replacement && search.q) continue
          setSkips((items) =>
            items.flatMap((row) =>
              questionKey(row) !== questionKey(item)
                ? [row]
                : replacement
                  ? [{ ...replacement, q: row.q }]
                  : [],
            ),
          )
        } catch {
          /* Keep the skip until a successful complete read. */
        }
      }
    })()
    return () => {
      cancellation.abort()
    }
  }, [attention.dataUpdatedAt, scope, settled, open, skips, loadedItems, search, http])
  const outstanding = skips
  const skipped = outstanding.filter((item) =>
    attentionItems.some((row) => questionKey(row) === questionKey(item)),
  )
  const isSkipped = (item: AttentionQueueItem) =>
    outstanding.some((skip) => questionKey(skip) === questionKey(item))
  const putBack = (id: string | undefined, destination: string | undefined) =>
    setSkips((items) => items.filter((item) => item.id !== id || item.destination !== destination))
  const go = (place: Place) => select(place.id, place.destination, place.attentionCursor)
  const [opening, setOpening] = useState(false)
  const view = librarySearchIdentity(search)
  // Any step to another address, or a command of the owner's, ends a lookup.
  const lookup = useRef(0)
  const [openedIn, setOpenedIn] = useState(view)
  if (openedIn !== view) {
    setOpenedIn(view)
    setOpening(false)
  }
  useLayoutEffect(() => {
    const end = () => {
      lookup.current += 1
    }
    end()
    // Leaving for another page is a step too, even if the owner comes back.
    return end
  }, [view])
  // A case replaced since the owner left it is refused when read, so a question
  // no longer in the queue is opened on the case that has it now. Undefined when
  // the owner went elsewhere, or recorded something, meanwhile.
  const currentCase = async (place: Place) => {
    const id = now(place.id)
    if (loadedItems.some((row) => row.id === id && row.destination === place.destination)) return id
    const mine = ++lookup.current
    setOpening(true)
    const successor = await http.getCaseSuccessor(id).catch(() => null)
    if (lookup.current !== mine) return undefined
    setOpening(false)
    return successor ?? id
  }
  const confirm = (item: Kept) => {
    const { id, destination } = item
    putBack(id, destination)
    setGiven((items) => [
      ...items.filter((item) => now(item.id) !== now(id) || item.destination !== destination),
      item,
    ])
  }
  return {
    beginAnswer: (key: string, question: boolean) => {
      const item = loadedItems.find(
        (row) => row.id === search.preview && row.destination === selectedDestination,
      )
      if (open && question && item) commands.current.set(key, { ...item, q: search.q })
    },
    confirmed: (id: string, command: DecisionCommand) => {
      if (!open) return
      if (command.outcome === 'withdraw')
        setGiven((items) =>
          items.filter(
            (item) => now(item.id) !== now(id) || item.destination !== command.destination,
          ),
        )
      else {
        const item = commands.current.get(command.idempotencyKey)
        if (item && !['pin', 'unpin'].includes(command.outcome)) confirm(item)
      }
      commands.current.delete(command.idempotencyKey)
    },
    count: scopedAnswers.length,
    pendingSkips: skips.filter(
      (item) => inScope(item) && !loadedItems.some((row) => questionKey(row) === questionKey(item)),
    ).length,
    retrySkips: () => attention.refetch(),
    skipped,
    isSkipped,
    // Another search's questions stay on screen while it reads; none opens then.
    waiting: attention.isPlaceholderData,
    returnPlace: returnPlace?.scope === scope ? returnPlace : null,
    /** A question is being looked up before it opens. */
    opening,
    /** The owner's own command comes before a question still being looked up. */
    interrupt: () => {
      lookup.current += 1
      setOpening(false)
    },
    putBack,
    skip: (item: AttentionQueueItem) =>
      setSkips([
        ...outstanding.filter((row) => questionKey(row) !== questionKey(item)),
        { ...item, q: search.q },
      ]),
    last:
      last &&
      search.preview &&
      last.id === now(search.preview) &&
      last.destination === selectedDestination
        ? undefined
        : last,
    reviewLast: async () => {
      if (!last || !search.preview || !selectedDestination || attention.isPlaceholderData) return
      const id = await currentCase(last)
      if (id === undefined) return
      const inspected = { ...last, id }
      setGiven((items) =>
        items.map((item) =>
          now(item.id) === last.id && item.destination === last.destination
            ? { ...item, id }
            : item,
        ),
      )
      setReturnPlace({
        id: search.preview,
        destination: selectedDestination,
        attentionCursor: search.attentionCursor,
        scope,
        inspected,
        reached: false,
      })
      await go(inspected)
    },
    returnToReview: async () => {
      if (returnPlace?.scope !== scope || attention.isPlaceholderData) return
      const id = await currentCase(returnPlace)
      if (id === undefined) return
      await go({ ...returnPlace, id })
      setReturnPlace(null)
    },
    restoreSkipped: async () => {
      if (attention.isPlaceholderData) return
      const first = skipped[0]
      setSkips(outstanding.filter((item) => !skipped.includes(item)))
      if (first) await go(first)
    },
  }
}
