import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import type { LibrarySearch, DecisionCommand } from './api/http'
import { matchesAttention, type useAttentionQueue } from './attentionQueue'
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
  const [answers, setAnswers] = useState<readonly Kept[]>([])
  const [returnPlace, setReturnPlace] = useState<
    (Place & { scope: string; inspected: string }) | null
  >(null)
  const scope = JSON.stringify([
    search.q,
    search.attentionLibrary,
    search.attentionField,
    search.attentionReason,
  ])
  const { attention, loadedItems, attentionItems } = queue
  const selection = JSON.stringify([search.preview, selectedDestination])
  const [previousSelection, setPreviousSelection] = useState(selection)
  // Only the server knows what a search matches, so under one a question counts
  // when it was met there. With no search, every question does.
  const inScope = (item: Kept) =>
    matchesAttention(item, search) && (!search.q || item.q === search.q)
  const scopedAnswers = answers.filter(inScope)
  const last = scopedAnswers.at(-1)
  if (selection !== previousSelection) {
    setPreviousSelection(selection)
    if (returnPlace?.inspected === previousSelection) setReturnPlace(null)
  }
  if (returnPlace && returnPlace.scope !== scope) setReturnPlace(null)
  if (open !== (search.attention === 'open')) {
    setOpen(search.attention === 'open')
    if (search.attention !== 'open') {
      setSkips([])
      setAnswers([])
      setReturnPlace(null)
    }
  }
  // Only a complete, successful current read can retire an absent skip. A
  // partial/failed read cannot prove that an outstanding question disappeared.
  const complete =
    !search.q &&
    attention.data !== undefined &&
    !attention.isFetching &&
    !attention.isError &&
    !attention.isPlaceholderData &&
    !attention.hasNextPage
  const successorReads = useRef({ stamp: '', reads: new Map<string, Promise<string | null>>() })
  useEffect(() => {
    if (!open || !complete) return
    const cancellation = new AbortController()
    const active = () => !cancellation.signal.aborted
    const stamp = `${scope}:${String(attention.dataUpdatedAt)}`
    if (successorReads.current.stamp !== stamp) successorReads.current = { stamp, reads: new Map() }
    const { reads } = successorReads.current
    const missing = skips.filter(
      (item) =>
        matchesAttention(item, search) &&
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
  }, [attention.dataUpdatedAt, scope, complete, open, skips, loadedItems, search, http])
  const outstanding = skips
  const skipped = outstanding.filter((item) =>
    attentionItems.some((row) => questionKey(row) === questionKey(item)),
  )
  const isSkipped = (item: AttentionQueueItem) =>
    outstanding.some((skip) => questionKey(skip) === questionKey(item))
  const putBack = (id: string | undefined, destination: string | undefined) =>
    setSkips((items) => items.filter((item) => item.id !== id || item.destination !== destination))
  const go = (place: Place) => select(place.id, place.destination, place.attentionCursor)
  const confirm = (item: Kept) => {
    const { id, destination } = item
    putBack(id, destination)
    setAnswers((items) => [
      ...items.filter((item) => item.id !== id || item.destination !== destination),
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
        setAnswers((items) =>
          items.filter((item) => item.id !== id || item.destination !== command.destination),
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
    putBack,
    skip: (item: AttentionQueueItem) =>
      setSkips([
        ...outstanding.filter((row) => questionKey(row) !== questionKey(item)),
        { ...item, q: search.q },
      ]),
    last:
      last && last.id === search.preview && last.destination === selectedDestination
        ? undefined
        : last,
    reviewLast: async () => {
      if (!last || !search.preview || !selectedDestination || attention.isPlaceholderData) return
      setReturnPlace({
        id: search.preview,
        destination: selectedDestination,
        attentionCursor: search.attentionCursor,
        scope,
        inspected: JSON.stringify([last.id, last.destination]),
      })
      await go(last)
    },
    returnToReview: async () => {
      if (returnPlace?.scope !== scope || attention.isPlaceholderData) return
      await go(returnPlace)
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
