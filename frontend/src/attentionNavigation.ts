import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import type { CaseDetailView, LibrarySearch } from './api/http'
import { attentionRows, matchesAttention, type useAttentionQueue } from './attentionQueue'
import type { AttentionQueueItem } from './routes/AttentionRail'
import { librarySearchIdentity } from './libraryPreparation'
import { useReviewSession, questionKey } from './reviewSession'

// A press reads at most twenty further pages. The owner can continue with Load
// more; neither a bound nor an empty nonterminal page means the queue ended.
const pageBudget = 20
export const useAttentionNavigation = ({
  search,
  queue,
  caseMoves,
  select,
  selectedLibrary,
  selectedDestination,
  selectedNeedsAttention,
}: {
  search: LibrarySearch
  selectedLibrary: string | undefined
  selectedDestination: string | undefined
  selectedNeedsAttention: boolean
  queue: ReturnType<typeof useAttentionQueue>
  /** The cases replaced while open this visit, each with the case that replaced it. */
  caseMoves: Readonly<Record<string, string>>
  select: (id: string, field: string, cursor: string | undefined) => Promise<void>
}) => {
  const identity = librarySearchIdentity(search)
  const current = useRef(identity)
  useLayoutEffect(() => {
    current.current = identity
  }, [identity])
  const answering = useRef<string | null>(null)
  const answeredInQueue = useRef(false)
  // Changing a decided or optional field leaves the owner where they are.
  const answeredQuestion = useRef(false)
  // The queue up to the question when its answer began: a refresh can take
  // the answered question out of it before the answer is confirmed.
  const answeredPast = useRef<ReadonlySet<string>>(new Set())
  // One move at a time, for the question it started from. A newer one, as from
  // an answer to another question, takes over from it.
  const [moving, setMoving] = useState<{ identity: string } | null>(null)
  const latestMove = useRef<{ identity: string } | null>(null)
  const busy = moving?.identity === identity
  const [notice, setNotice] = useState<{ identity: string; text: string } | null>(null)
  const filtering = Boolean(
    search.attentionLibrary ?? search.attentionField ?? search.attentionReason,
  )
  const { attention, loadedItems } = queue
  const session = useReviewSession(search, queue, caseMoves, selectedDestination, select)
  const attentionItems = queue.attentionItems.filter(
    (item) =>
      !session.isSkipped(item) ||
      (item.id === search.preview && item.destination === selectedDestination),
  )
  const isOpen = (item: AttentionQueueItem) =>
    item.id === search.preview && item.destination === selectedDestination
  const index = attentionItems.findIndex(isOpen)
  // The open question's place among every row read. A filter can hide it
  // from the queue, but its answer still moves on from here.
  const place = loadedItems.findIndex(isOpen)
  const upToOpen = () =>
    new Set(loadedItems.slice(0, place + 1).map((item) => `${item.id}:${item.destination}`))
  const locating = Boolean(
    search.preview &&
    selectedDestination &&
    selectedNeedsAttention &&
    (!search.attentionField || search.attentionField === selectedDestination) &&
    (!search.attentionLibrary || search.attentionLibrary === selectedLibrary) &&
    place < 0,
  )
  // Filter searches consume empty pages too, without an unbounded eager read
  // of a large library. Counts remain explicitly about the loaded prefix.
  useEffect(() => {
    if (
      search.attention !== 'open' ||
      (!filtering && !locating) ||
      busy ||
      attention.isFetching ||
      attention.isError ||
      attention.isPlaceholderData ||
      !attention.hasNextPage ||
      (attention.data?.pages.length ?? 0) >= pageBudget
    )
      return
    void attention.fetchNextPage()
  }, [search.attention, filtering, locating, busy, attentionItems.length, attention])
  const locatingAnswer =
    search.attention === 'open' &&
    locating &&
    (attention.isPending || attention.hasNextPage) &&
    !attention.isError &&
    (attention.data?.pages.length ?? 0) < pageBudget
  const move = async (step: -1 | 1, answered?: CaseDetailView['fields'], skipping?: string) => {
    if ((busy && !answered) || attention.isPlaceholderData || search.attention !== 'open') return
    if (index < 0 && !skipping && !(answered && answeredQuestion.current)) return
    const origin = identity
    const operation = { identity }
    latestMove.current = operation
    setMoving(operation)
    setNotice(null)
    // The exact case refresh rules out every answered field on this work. The
    // old queue supplies order only, never authority to offer a decided field.
    const eligible = (item: AttentionQueueItem) =>
      matchesAttention(item, search) &&
      (!session.isSkipped(item) || (!answered && !skipping && isOpen(item))) &&
      questionKey(item) !== skipping &&
      (!answered ||
        item.id !== search.preview ||
        answered.some((field) => field.destination === item.destination && field.needsAttention))
    const past = place < 0 ? answeredPast.current : upToOpen()
    try {
      let result = answered ? await attention.refetch() : attention
      for (let page = 0; page <= pageBudget; page++) {
        if (current.current !== origin || latestMove.current !== operation) return
        if (result.isError || result.isPlaceholderData) {
          setNotice({
            identity: origin,
            text: 'Questions could not be loaded. Try again in Attention.',
          })
          return
        }
        const items = attentionRows(result.data).filter(eligible)
        const position = items.findIndex(isOpen)
        const target =
          answered || skipping
            ? items.find((item) => !past.has(`${item.id}:${item.destination}`))
            : step === -1
              ? items[position - 1]
              : items[position + 1]
        if (target) {
          await select(target.id, target.destination, target.attentionCursor)
          return
        }
        if (step === -1 || !result.data?.pages.at(-1)?.nextCursor) {
          // Answers and skips wrap to an earlier outstanding question;
          // ordinary navigation stops at the end without setting anything aside.
          if ((answered || skipping) && items[0])
            await select(items[0].id, items[0].destination, items[0].attentionCursor)
          else
            setNotice({
              identity: origin,
              text: session.pendingSkips
                ? 'Skipped questions still need to be checked.'
                : skipping || (answered && session.skipped.length)
                  ? 'Only skipped questions remain in this view.'
                  : answered
                    ? 'No questions remain in this view.'
                    : 'Last question in this view.',
            })
          return
        }
        if (page === pageBudget) {
          setNotice({
            identity: origin,
            text: 'More questions remain. Load more in Attention to continue.',
          })
          return
        }
        result = await attention.fetchNextPage()
      }
    } finally {
      setMoving((now) => (now === operation ? null : now))
    }
  }
  return {
    session,
    clearNotice: () => setNotice(null),
    confirmed: session.confirmed,
    skip: async () => {
      const item = queue.attentionItems.find(isOpen)
      if (!item || busy || attention.isPlaceholderData) return
      session.skip(item)
      await move(1, undefined, questionKey(item))
    },
    skipped: queue.attentionItems.some((item) => isOpen(item) && session.isSkipped(item)),
    putBack: () => {
      setNotice(null)
      session.putBack(search.preview, selectedDestination)
    },
    canSkip: queue.attentionItems.some(isOpen),
    queued: index >= 0,
    busy: busy || locatingAnswer || session.opening,
    locatingAnswer,
    beginAnswer: (key: string, destination: string) => {
      session.beginAnswer(key, selectedNeedsAttention && destination === selectedDestination)
      answering.current = identity
      answeredInQueue.current = search.attention === 'open'
      answeredQuestion.current = selectedNeedsAttention && destination === selectedDestination
      answeredPast.current = upToOpen()
    },
    notice:
      notice?.identity === identity
        ? notice.text
        : locating && attention.isError
          ? 'Questions could not be loaded. Try again in Attention.'
          : null,
    previous: index > 0,
    next: index >= 0 && (index < attentionItems.length - 1 || attention.hasNextPage),
    move,
    answered: async (_destination: string, fields: CaseDetailView['fields']) => {
      if (answeredInQueue.current && answering.current !== identity) return true
      if (search.attention !== 'open') return false
      if (answering.current !== identity) return true
      if (!session.returnPlace) await move(1, fields)
      return true
    },
  }
}
