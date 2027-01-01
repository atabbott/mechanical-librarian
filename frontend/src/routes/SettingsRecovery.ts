import type { QueryClient } from '@tanstack/react-query'
import type { ContextType } from 'react'
import { sessionRefreshedCopy } from '../api/http'
import type { SettingsView } from '../api/http'
import { clone, same, rebaseSettings } from '../settingsDraft'
import { useCallback, useContext, useSyncExternalStore } from 'react'
import type { SetStateAction } from 'react'
import { DraftContext } from '../sessionDraft'
import type { Document } from '../settingsDraft'

// Only closed recovery facts and the nonsecret submitted document survive a
// route change. In particular, never retain the mutation, request or error.
export interface SettingsRecovery {
  status:
    'idle' | 'failed' | 'uncertain' | 'stale' | 'unconfirmed' | 'invalid' | 'rebased' | 'continued'
  conflicts: number
  buildStale: boolean
  refusal: string
  refusedKeys: boolean
  reconciliation: 'idle' | 'checking' | 'failed' | 'stale' | 'checked'
  submitted: Document | null
  saved: boolean
  generation: number
}
const initial: SettingsRecovery = {
  status: 'idle',
  conflicts: 0,
  buildStale: false,
  refusal: '',
  refusedKeys: false,
  reconciliation: 'idle',
  submitted: null,
  saved: false,
  generation: 0,
}

// The flag remembers only that a key change was refused, never its value.
export function settingsRefusalCopy(recovery: SettingsRecovery, hasKeyChanges: boolean) {
  if (!recovery.refusedKeys || hasKeyChanges) return recovery.refusal
  return recovery.refusal === sessionRefreshedCopy
    ? 'Your session was refreshed. Make your key changes again before saving.'
    : 'Nothing was saved. Make your key changes again before saving.'
}

export function useSettingsRecovery() {
  const store = useContext(DraftContext)
  const subscribe = useCallback(
    (listener: () => void) => store?.subscribe(listener) ?? (() => undefined),
    [store],
  )
  const snapshot = useCallback(
    () => (store?.values.get('settings-recovery') as SettingsRecovery | undefined) ?? initial,
    [store],
  )
  const recovery = useSyncExternalStore(subscribe, snapshot)
  const setRecovery = useCallback(
    (next: SetStateAction<SettingsRecovery>) => {
      store?.values.set('settings-recovery', typeof next === 'function' ? next(snapshot()) : next)
      store?.notify()
    },
    [store, snapshot],
  )
  return [recovery, setRecovery] as const
}

export interface SettingsDraft {
  base: Document
  draft: Document
  authority: SettingsView['authority']
}

// The editor that started the request may have unmounted. Apply the reply
// to the tab's latest committed edit, never to its old render (#3018).
export async function acceptSettingsReadback(
  drafts: ContextType<typeof DraftContext>,
  queryClient: QueryClient,
  reply: SettingsView,
  submitted: Document,
) {
  // Cancellation also rejects late query completions when a transport ignores abort.
  const known = queryClient.getQueryData<SettingsView>(['settings'])
  await queryClient.cancelQueries({ queryKey: ['settings'], exact: true })
  const cached = queryClient.getQueryData<SettingsView>(['settings'])
  // Cancelling may restore a query's pre-fetch snapshot. Keep any newer
  // acknowledged same-authority value that was present before cancellation.
  const value = [known, cached].reduce<SettingsView>(
    (newest, candidate) =>
      candidate?.authority === reply.authority &&
      candidate.document.revision > newest.document.revision
        ? candidate
        : newest,
    reply,
  )
  const current = drafts?.values.get('settings') as SettingsDraft | undefined
  const base = clone(value.document)
  const acknowledged = clone(reply.document)
  let draft = acknowledged
  if (current?.authority === reply.authority && !same(current.draft, submitted)) {
    // Both the server's normalisation and later keystrokes descend from the
    // submitted document. Only here does the owner's edit take precedence.
    draft = rebaseSettings(submitted, acknowledged, {
      ...current.draft,
      revision: acknowledged.revision,
    })[0]
  }
  const rebased = value.document.revision > reply.document.revision
  let conflicts = 0
  if (rebased) [draft, conflicts] = rebaseSettings(acknowledged, draft, base)
  const kept = !same(draft, base)
  drafts?.values.set('settings', { base, draft, authority: value.authority })
  drafts?.mark('settings', kept)
  queryClient.setQueryData(['settings'], value)
  queryClient.setQueryData(['appearance'], { reduced_motion: value.document.reduced_motion })
  return { kept, rebased, conflicts }
}
