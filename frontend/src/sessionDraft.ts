import type { ReviewHttp } from './api/http'
import {
  createContext,
  useContext,
  useEffect,
  useEffectEvent,
  useLayoutEffect,
  useState,
} from 'react'
import type { Dispatch, SetStateAction } from 'react'

type DraftKey =
  'policy' | 'settings' | 'settings-recovery' | `field:${string}` | `contextual:${string}`
type DraftKeys = ReadonlySet<DraftKey>

// Owned by the signed-in shell. No draft goes to storage, the URL or another
// tab. Only the presence of an edit needs to re-render navigation.
export function useDraftStore() {
  const [keys, setKeys] = useState<DraftKeys>(() => new Set())
  const [store] = useState(() => ({
    values: new Map<DraftKey, unknown>(),
    listeners: new Set<() => void>(),
    subscribe(listener: () => void) {
      this.listeners.add(listener)
      return () => {
        this.listeners.delete(listener)
      }
    },
    notify() {
      for (const listener of this.listeners) listener()
    },
    fieldDraftToken(caseId: string, destination: string) {
      return JSON.stringify(this.values.get(`field:${caseId}:${destination}`))
    },
    // A decision can finish while the editor is off screen. A superseded
    // case can no longer be reached, even through the work list.
    forgetFieldDrafts(caseId: string, destination?: string) {
      const prefix = `field:${caseId}:`
      for (const key of this.values.keys()) {
        if (destination ? key === prefix + destination : key.startsWith(prefix)) {
          this.values.delete(key)
          this.mark(key, false)
        }
      }
    },
    mark(key: DraftKey, dirty: boolean) {
      setKeys((previous) => {
        if (previous.has(key) === dirty) return previous
        const next = new Set(previous)
        if (dirty) next.add(key)
        else next.delete(key)
        return next
      })
    },
  }))
  return { store, keys }
}
export const DraftContext = createContext<ReturnType<typeof useDraftStore>['store'] | null>(null)
export const DraftKeysContext = createContext<DraftKeys>(new Set())

export function useWorkDrafts(caseId: string | undefined) {
  const keys = useContext(DraftKeysContext)
  const prefix = `field:${caseId ?? ''}:`
  return caseId
    ? [...keys].filter((key) => key.startsWith(prefix)).map((key) => key.slice(prefix.length))
    : []
}

// The editor owns one key for its lifetime. Remember only committed renders,
// including the last keystroke before switching routes.
export function useSessionDraft<T>(
  key: DraftKey,
  initial: T | (() => T),
): [T, Dispatch<SetStateAction<T>>] {
  const store = useContext(DraftContext)
  const [value, setValue] = useState<T>(() => {
    if (store?.values.has(key)) return store.values.get(key) as T
    return typeof initial === 'function' ? (initial as () => T)() : initial
  })
  useLayoutEffect(() => {
    if (value === null) store?.values.delete(key)
    else store?.values.set(key, value)
  }, [store, key, value])
  return [value, setValue]
}

export function useDraftIndicator(key: DraftKey, dirty: boolean) {
  const store = useContext(DraftContext)
  useLayoutEffect(() => store?.mark(key, dirty), [store, key, dirty])
}

// Once per entry, include drafts outside the visible page or filter. Snapshot
// contents and entry lifetime keep old reads from erasing newer work.
export function useDraftSuccessors(
  http: ReviewHttp,
  onSuccessor: (predecessor: string, successor: string) => void,
) {
  const drafts = useContext(DraftContext)
  const confirmed = useEffectEvent(onSuccessor)
  useEffect(() => {
    if (!drafts) return
    const entry = new AbortController()
    const entries = new Map(
      [...drafts.values]
        .filter(([key]) => key.startsWith('field:'))
        .map(([key, value]) => [key, JSON.stringify(value)]),
    )
    const cases = new Set([...entries.keys()].map((key) => key.slice(6, key.lastIndexOf(':'))))
    void (async () => {
      // Bound concurrency independently of the number of remembered works.
      for (const caseId of cases) {
        const successor = await http.getCaseSuccessor(caseId, entry.signal).catch(() => null)
        if (entry.signal.aborted) return
        if (successor === null || successor === caseId) continue
        const prefix = `field:${caseId}:`
        const live = [...drafts.values].filter(([key]) => key.startsWith(prefix))
        const captured = [...entries.keys()].filter((key) => key.startsWith(prefix))
        const unchanged =
          live.length === captured.length &&
          live.every(([key, value]) => entries.get(key) === JSON.stringify(value))
        if (!unchanged) continue
        drafts.forgetFieldDrafts(caseId)
        confirmed(caseId, successor)
      }
    })()
    return () => {
      entry.abort()
    }
  }, [drafts, http])
}
