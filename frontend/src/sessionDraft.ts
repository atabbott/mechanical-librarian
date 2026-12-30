import { createContext, useContext, useLayoutEffect, useState } from 'react'
import type { Dispatch, SetStateAction } from 'react'

type DraftKey = 'policy' | 'settings' | `field:${string}`
type DraftKeys = ReadonlySet<DraftKey>

// Owned by the signed-in shell. No draft goes to storage, the URL or another
// tab. Only the presence of an edit needs to re-render navigation.
export function useDraftStore() {
  const [keys, setKeys] = useState<DraftKeys>(() => new Set())
  const [store] = useState(() => ({
    values: new Map<DraftKey, unknown>(),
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
