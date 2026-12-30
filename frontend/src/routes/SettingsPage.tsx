import {
  acceptSettingsReadback,
  settingsRefusalCopy,
  useSettingsRecovery,
} from './SettingsRecovery'
import type { SettingsDraft, SettingsRecovery } from './SettingsRecovery'
import { SettingsSecret } from './SettingsSecret'
import { queryWorkClass, useRequiredQuery as useQuery } from '../queryWork'
import { useIsMutating, useMutation } from '@tanstack/react-query'
import { useBlocker } from '@tanstack/react-router'
import { useContext, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import type { Dispatch, ReactNode, RefObject, SetStateAction } from 'react'

import {
  AmbiguousMutationError,
  ApiError,
  BuildMismatchError,
  signInLocation,
  refusalCopy,
  settingsProviderKeyless,
} from '../api/http'
import type { SettingsView, SettingsWrite } from '../api/http'
import { Button } from '../components/Button'
import { ChangeCount } from '../components/ChangeCount'
import { Disclosure } from '../components/Disclosure'
import { Dropdown } from '../components/Dropdown'
import { FieldInput, FieldRow } from '../components/FieldRow'
import { FinishTray } from '../components/FinishTray'
import { IdentifierImportEntry, IdentifierImportSheet } from '../components/IdentifierImport'
import { OtherBrowsersSettings } from '../components/OtherBrowsersSettings'
import type { OtherBrowsersState } from '../components/OtherBrowsersSettings'
import { OwnerPasswordSettings } from '../components/OwnerPasswordSettings'
import { RestorePointOffer } from '../components/RestorePointOffer'
import type { ReplacedSecret } from '../components/RestorePointOffer'
import { RestorePointSettings } from '../components/RestorePointSettings'
import type { RestorePointState } from '../components/RestorePointSettings'
import { RunningBuild } from '../components/RunningBuild'
import { ReviewerAccessPanel } from '../components/ReviewerAccessPanel'
import { SegmentedControl } from '../components/SegmentedControl'
import { SourceLibraries } from '../components/SourceLibraries'
import { ReloadApplication, StaleBuildRead } from '../components/StaleBuildRead'
import { StatusPill } from '../components/StatusPill'
import { controlId, descriptionId, offOn, unitId } from '../fieldControls'
import { focusAfterRetry, retryInPlace } from '../focusAfterRetry'
import { routeFailureCopy } from '../routeFailure'
import { DraftContext, DraftKeysContext, useDraftIndicator, useSessionDraft } from '../sessionDraft'
import { useOwnerPasswordForm } from '../ownerPasswordForm'
import { languageName } from '../labels'
import { chooseTheme, useThemeChoice } from '../theme'
import { ProviderThrottleNotice, settingsRoute, useReviewContext } from '../router'
import {
  clone,
  describeChanges,
  hasCoverSwitch,
  languageChoices,
  libraryLanguageLimit,
  motionWord,
  newProvider,
  numberFields,
  numberWords,
  onOffWord,
  providerLabel,
  readNumber,
  rebaseSettings,
  same,
  sectionLabel,
  sectionOf,
  sections,
  shownNumber,
  sizeAside,
  switchSource,
  tickSource,
  unitFactor,
  validationErrors,
  writeNumber,
} from '../settingsDraft'
import type { Document, Group, NumberField, SecretWrite } from '../settingsDraft'

// A library's ordered languages, first preferred (#1466). Each change names
// where focus goes next, as a field id the editor focuses after it renders:
// the moved entry's button, the entry now in the removed one's place, or the
// picker once the list is empty.
const LibraryLanguages = ({
  fieldId,
  title,
  languages,
  locked,
  onChange,
}: {
  fieldId: string
  title: string
  languages: readonly string[]
  locked: boolean
  onChange: (next: string[], focus: string | null) => void
}) => {
  const entry = (code: string, action: 'up' | 'down' | 'remove') => `${fieldId}.${code}.${action}`
  const full = languages.length >= libraryLanguageLimit
  const move = (index: number, offset: -1 | 1) => {
    const next = [...languages]
    const code = next[index] ?? ''
    next.splice(index, 1)
    next.splice(index + offset, 0, code)
    // The same button while it can move the entry further, else the other one.
    const [onward, back] = offset === -1 ? (['up', 'down'] as const) : (['down', 'up'] as const)
    const further = offset === -1 ? index + offset > 0 : index + offset < next.length - 1
    onChange(next, entry(code, further ? onward : back))
  }
  const remove = (index: number) => {
    const next = languages.filter((_, position) => position !== index)
    const neighbour = next[Math.min(index, next.length - 1)]
    onChange(next, neighbour === undefined ? `${fieldId}.add` : entry(neighbour, 'remove'))
  }
  const list = languages.length ? (
    <ol className="settings-languages" aria-label={`Languages for ${title}`}>
      {languages.map((code, index) => {
        const name = languageName(code)
        return (
          <li key={code}>
            <span>{name}</span>
            {index === 0 ? <StatusPill tone="accent">Preferred</StatusPill> : null}
            {locked ? null : (
              <span className="settings-language-actions">
                <button
                  type="button"
                  id={controlId(entry(code, 'up'))}
                  aria-label={`Move ${name} up`}
                  disabled={index === 0}
                  onClick={() => move(index, -1)}
                >
                  Move up
                </button>
                <button
                  type="button"
                  id={controlId(entry(code, 'down'))}
                  aria-label={`Move ${name} down`}
                  disabled={index === languages.length - 1}
                  onClick={() => move(index, 1)}
                >
                  Move down
                </button>
                <button
                  type="button"
                  id={controlId(entry(code, 'remove'))}
                  aria-label={`Remove ${name}`}
                  onClick={() => remove(index)}
                >
                  Remove
                </button>
              </span>
            )}
          </li>
        )
      })}
    </ol>
  ) : (
    <p className="settings-empty-associations">{locked ? 'No languages.' : 'No languages yet.'}</p>
  )
  if (locked) return list
  return (
    <div className="settings-language-editor" id={controlId(fieldId)}>
      {list}
      <div id={controlId(`${fieldId}.add`)}>
        <Dropdown
          ariaLabel={`Add a language to ${title}`}
          describedBy={full ? controlId(`${fieldId}.limit`) : undefined}
          value=""
          disabled={full}
          options={[{ value: '', label: 'Add a language' }, ...languageChoices(languages)]}
          onChange={(code) =>
            onChange(
              [...languages, code],
              languages.length + 1 >= libraryLanguageLimit ? entry(code, 'remove') : null,
            )
          }
        />
      </div>
      {full ? (
        <p className="settings-empty-associations" id={controlId(`${fieldId}.limit`)}>
          A library can have up to {libraryLanguageLimit} languages. Remove one to add another.
        </p>
      ) : null}
    </div>
  )
}

// The saved notice floats above the bottom edge. While it is shown it
// publishes its height, re-measured on each render and resize (zoom included),
// so a focused control scrolls clear of it as it does of the finish tray.
const SavedNotice = ({
  ref,
  focusable = false,
  children,
}: {
  ref?: RefObject<HTMLParagraphElement | null>
  focusable?: boolean
  children: ReactNode
}) => {
  const own = useRef<HTMLParagraphElement>(null)
  const notice = ref ?? own
  useLayoutEffect(() => {
    const root = document.documentElement
    const measure = () => {
      if (notice.current)
        root.style.setProperty(
          '--settings-saved-height',
          `${String(notice.current.offsetHeight)}px`,
        )
    }
    measure()
    window.addEventListener('resize', measure)
    return () => {
      window.removeEventListener('resize', measure)
      root.style.removeProperty('--settings-saved-height')
    }
  }, [notice, children])
  return (
    <p className="settings-saved" role="status" tabIndex={focusable ? -1 : undefined} ref={notice}>
      {children}
    </p>
  )
}

const saveKey = ['settings-save'] as const

export default function SettingsPage() {
  const { http, queryClient } = useReviewContext()
  const drafts = useContext(DraftContext)
  const hasDraft = useContext(DraftKeysContext).has('settings')
  const acceptReadback = (reply: SettingsView, submitted: Document) =>
    acceptSettingsReadback(drafts, queryClient, reply, submitted)
  const query = useQuery({
    queryKey: ['settings'] as const,
    queryFn: (queryContext) => http.getSettings(queryContext.signal, queryWorkClass(queryContext)),
    staleTime: 15_000,
    retry: false,
  })
  const [recovery, setRecovery] = useSettingsRecovery()
  const { saved, reconciliation, generation } = recovery
  const setSaved = (saved: boolean) => setRecovery((current) => ({ ...current, saved }))
  const setReconciliation = (reconciliation: typeof recovery.reconciliation) =>
    setRecovery((current) => ({ ...current, reconciliation }))
  // Held here because the editor below remounts on every save.
  const passwordForm = useOwnerPasswordForm()
  const otherBrowsers = useState<OtherBrowsersState>({ kind: 'idle' })
  const restorePoint = useState<RestorePointState>({ kind: 'idle' })
  // A key or the password replaced on this page, while it offers the restore point's delete.
  const replaced = useState<ReplacedSecret | null>(null)
  const reconciliationTarget = useRef<HTMLDivElement>(null)
  const staleReload = useRef<HTMLButtonElement>(null)
  const loadRegion = useRef<HTMLElement>(null)
  const loadRetry = useRef<HTMLButtonElement>(null)
  useLayoutEffect(() => {
    ;(reconciliation === 'stale' ? staleReload : reconciliationTarget).current?.focus()
  }, [reconciliation])
  const reconcileUncertainSave = async (submitted = recovery.submitted) => {
    setSaved(false)
    setReconciliation('checking')
    const result = await query.refetch()
    if (result.isSuccess) {
      // The new editor must open on the authoritative readback, even if the
      // save failed without advancing the revision.
      if (submitted) await acceptReadback(result.data, submitted)
      setRecovery((current) => ({
        ...current,
        submitted: null,
        status: 'idle',
        generation: current.generation + 1,
        reconciliation: 'checked',
      }))
    } else setReconciliation(result.error instanceof BuildMismatchError ? 'stale' : 'failed')
  }
  if (query.data === undefined) {
    const failure = routeFailureCopy(query.error)
    return (
      <section
        ref={loadRegion}
        className="settings-state"
        aria-busy={query.isPending}
        data-route-focus
        tabIndex={-1}
      >
        <h1>
          {query.isPending
            ? 'Loading settings…'
            : query.error instanceof BuildMismatchError
              ? 'Settings were not loaded'
              : 'Settings could not be loaded'}
        </h1>
        {query.isPending ? null : query.error instanceof BuildMismatchError ? (
          <ReloadApplication ref={loadRetry} />
        ) : (
          <>
            <p role="alert">{failure.message}</p>
            {hasDraft && failure.action === 'retry' ? (
              <p>Your changes are still in this tab.</p>
            ) : null}
            {failure.detail ? (
              <details>
                <summary>Technical detail</summary>
                <code>{failure.detail}</code>
              </details>
            ) : null}
            {failure.action === 'sign-in' ? (
              <a href={signInLocation()}>Sign in again</a>
            ) : failure.action === 'retry' ? (
              <button
                type="button"
                ref={loadRetry}
                onClick={() =>
                  retryInPlace(
                    () => loadRegion.current,
                    () => query.refetch(),
                    (result) =>
                      result.isSuccess
                        ? document.querySelector<HTMLElement>('.settings-route')
                        : loadRetry.current,
                  )
                }
              >
                Try again
              </button>
            ) : null}
          </>
        )}
      </section>
    )
  }
  return (
    <>
      <ProviderThrottleNotice />
      {saved ? <SavedNotice>Settings saved and in use.</SavedNotice> : null}
      {reconciliation === 'stale' ? (
        <div key="stale" className="settings-stale-recovery">
          <StaleBuildRead lead="No answer came back for the Settings save." ref={staleReload} />
        </div>
      ) : reconciliation !== 'idle' ? (
        <div
          className="settings-stale-recovery"
          role="alert"
          tabIndex={-1}
          ref={reconciliationTarget}
        >
          {reconciliation === 'checking' ? (
            <p>No answer came back. Loading the saved settings.</p>
          ) : reconciliation === 'failed' ? (
            <>
              <p>
                No answer came back, and the saved settings could not be loaded. Load them before
                you save again.
              </p>
              <button type="button" onClick={() => void reconcileUncertainSave()}>
                Load saved settings
              </button>
            </>
          ) : (
            <p>Saved settings loaded. Check whether your changes are there before saving again.</p>
          )}
        </div>
      ) : null}
      <SettingsEditor
        key={`${query.data.authority}:${String(generation)}`}
        view={query.data}
        passwordForm={passwordForm}
        otherBrowsers={otherBrowsers}
        restorePoint={restorePoint}
        replaced={replaced}
        saveBlocked={
          reconciliation === 'checking' || reconciliation === 'failed' || reconciliation === 'stale'
        }
        reloadEnded={reconciliation === 'failed' || reconciliation === 'stale'}
        onSaved={async (value, submitted) => {
          const kept = await acceptReadback(value, submitted)
          setRecovery((current) => ({
            ...current,
            reconciliation: 'idle',
            status: kept ? 'continued' : 'idle',
            saved: !kept,
            generation: current.generation + (kept ? 0 : 1),
          }))
        }}
        onEdited={() => setSaved(false)}
        onStale={async () => {
          setSaved(false)
          const result = await query.refetch()
          if (!result.isSuccess && result.error instanceof BuildMismatchError)
            setRecovery((current) => ({ ...current, buildStale: true }))
          return result
        }}
        onUncertain={(submitted) => {
          setRecovery((current) => ({ ...current, submitted }))
          return reconcileUncertainSave(submitted)
        }}
      />
    </>
  )
}

// A replaced or cleared key leaves its earlier value in the restore point (#2770).
const replacesKey = (sent: SettingsWrite) => sent.secrets.some((item) => item.operation !== 'set')

const SettingsEditor = ({
  view,
  passwordForm,
  otherBrowsers,
  restorePoint,
  replaced: [replaced, setReplaced],
  saveBlocked,
  reloadEnded,
  onSaved,
  onEdited,
  onStale,
  onUncertain,
}: {
  view: SettingsView
  passwordForm: ReturnType<typeof useOwnerPasswordForm>
  otherBrowsers: [OtherBrowsersState, Dispatch<SetStateAction<OtherBrowsersState>>]
  restorePoint: [RestorePointState, Dispatch<SetStateAction<RestorePointState>>]
  replaced: [ReplacedSecret | null, Dispatch<SetStateAction<ReplacedSecret | null>>]
  saveBlocked: boolean
  /** The reload after an uncertain save failed or met a newer build: nothing is still coming. */
  reloadEnded: boolean
  onSaved: (value: SettingsView, submitted: Document) => Promise<void>
  onEdited: () => void
  onStale: () => Promise<unknown>
  onUncertain: (submitted: Document) => Promise<void>
}) => {
  const { http, queryClient } = useReviewContext()
  const drafts = useContext(DraftContext)
  const saving = useIsMutating({ mutationKey: saveKey }) > 0
  const { group: active } = settingsRoute.useSearch()
  const navigate = settingsRoute.useNavigate()
  const [{ base, draft, authority }, setSession] = useSessionDraft<SettingsDraft>(
    'settings',
    () => ({
      base: clone(view.document),
      draft: clone(view.document),
      authority: view.authority,
    }),
  )
  const setDraft = (next: SetStateAction<Document>) =>
    setSession((current) => ({
      ...current,
      draft: typeof next === 'function' ? next(current.draft) : next,
    }))
  const [secrets, setSecrets] = useState<Record<string, SecretWrite>>({})
  const secretEdits = Object.values(secrets).some(
    (secret) => secret.operation === 'clear' || Boolean(secret.value),
  )
  useBlocker({
    disabled: !secretEdits,
    shouldBlockFn: ({ next }) =>
      next.pathname !== '/settings' &&
      !window.confirm(
        saving
          ? 'Leave Settings while the key change is still saving? The save continues, and this tab forgets the key.'
          : 'Leave Settings and discard unsaved key changes? Other settings drafts stay in this tab.',
      ),
  })
  const [recovery, setRecovery] = useSettingsRecovery()
  const { status, conflicts, buildStale } = recovery
  const [rebaseOutcome, setRebaseOutcome] = useState<Pick<
    SettingsRecovery,
    'status' | 'conflicts'
  > | null>(null)
  // Publish a local rebase only after its render commits. The shared outcome
  // can then wake another mount without updating its parent during render.
  useLayoutEffect(() => {
    if (rebaseOutcome) setRecovery((current) => ({ ...current, ...rebaseOutcome }))
  }, [rebaseOutcome, setRecovery])
  const setStatus = (next: SetStateAction<typeof status>) =>
    setRecovery((current) => ({
      ...current,
      status: typeof next === 'function' ? next(current.status) : next,
    }))
  const setBuildStale = (buildStale: boolean) =>
    setRecovery((current) => ({ ...current, buildStale }))
  const [announcement, setAnnouncement] = useState('')
  const [reviewing, setReviewing] = useState(false)
  const [advancedOpen, setAdvancedOpen] = useState(false)
  const [discardGeneration, setDiscardGeneration] = useState(0)
  const [libraryPage, setLibraryPage] = useState(0)
  // The saved library whose identifiers file import is open, in the list's place.
  const [importingName, setImporting] = useState<string | null>(null)
  // While an import is being linked, the section menu cannot leave it.
  const [importBusy, setImportBusy] = useState(false)
  const [focusTarget, setFocusTarget] = useState<string | null>(null)
  const statusTarget = useRef<HTMLParagraphElement>(null)
  // Set once a save meets a newer build: no later save can succeed in this tab.
  const statusReload = useRef<HTMLButtonElement>(null)
  const routeSection = useRef<HTMLElement>(null)
  const sectionHeading = useRef<HTMLHeadingElement>(null)
  // The loading state that held route focus has just unmounted; keep focus in
  // the route rather than leave it on the document body.
  useLayoutEffect(() => {
    if (document.activeElement === null || document.activeElement === document.body)
      routeSection.current?.focus({ preventScroll: true })
  }, [])
  // Newer saved values (another tab, or the separate Policy description save)
  // are merged under the draft instead of replacing it.
  const readback = drafts?.values.get('settings') as SettingsDraft | undefined
  if (authority !== view.authority) {
    setSession({
      base: clone(view.document),
      draft: clone(view.document),
      authority: view.authority,
    })
    setSecrets({})
  } else if (
    view.document.revision !== base.revision &&
    readback?.base.revision === view.document.revision &&
    readback.authority === view.authority
  ) {
    // This tab's save completed while we were editing or visiting another
    // route. Keep the live controls mounted and the caret where it was.
    setSession(readback)
    setSecrets({})
    setRebaseOutcome({
      status: same(readback.draft, readback.base) ? 'idle' : 'continued',
      conflicts: 0,
    })
  } else if (view.document.revision !== base.revision) {
    const [merged, count] = rebaseSettings(base, draft, view.document)
    const kept = !same(draft, base)
    // A pending secret follows the key's newer presence: a value becomes a set
    // or a replacement to match, and a clear of an absent key is dropped.
    const pending = Object.fromEntries(
      Object.entries(secrets).flatMap(([fieldId, item]): [string, SecretWrite][] => {
        const configured = view.secrets.some(
          (entry) => entry.field_id === fieldId && entry.configured,
        )
        if (item.operation === 'clear') return configured ? [[fieldId, item]] : []
        return [[fieldId, { ...item, operation: configured ? 'replace' : 'set' }]]
      }),
    )
    setSession({ base: clone(view.document), draft: merged, authority: view.authority })
    setSecrets(pending)
    setRebaseOutcome({
      conflicts: count,
      status: kept || Object.keys(pending).length ? 'rebased' : 'idle',
    })
  }
  const mutation = useMutation({
    mutationKey: saveKey,
    mutationFn: ({ write }: { write: SettingsWrite; submitted: Document }) =>
      http.writeSettings(write),
    retry: false,
    onSuccess: (value, { write: sent, submitted }) => {
      if (replacesKey(sent)) setReplaced('key')
      return onSaved(value, submitted)
    },
    onError: (error, { write: sent, submitted }) => {
      // A newer build refuses the save with a 409 too; it is not a conflict to rebase.
      if (error instanceof BuildMismatchError) {
        setBuildStale(true)
        focusAfterRetry(() => statusReload.current)
      } else if (error instanceof ApiError && error.status === 409) {
        setStatus('stale')
        void onStale().then(() =>
          setStatus((current) => (current === 'stale' ? 'unconfirmed' : current)),
        )
      } else if (
        error instanceof AmbiguousMutationError ||
        (error instanceof ApiError && (error.status === 0 || error.status >= 500))
      ) {
        setStatus('uncertain')
        // The offer deletes nothing, so a key that may have been replaced is enough.
        if (replacesKey(sent)) setReplaced('key')
        return onUncertain(submitted)
      } else {
        setRecovery((current) => ({
          ...current,
          status: 'failed',
          saved: false,
          refusal: refusalCopy(error, 'Nothing was saved. Check the values and save again.'),
          refusedKeys: sent.secrets.length > 0,
        }))
        requestAnimationFrame(() => statusTarget.current?.focus())
      }
    },
  })
  const themeChoice = useThemeChoice()
  const errors = useMemo(() => validationErrors(draft, secrets, view), [draft, secrets, view])
  const fieldError = (fieldId: string) => errors.find((item) => item.fieldId === fieldId)?.message
  const changes = useMemo(
    () => describeChanges(base, draft, secrets, view),
    [base, draft, secrets, view],
  )
  const changed = changes.length > 0
  const keptDraft = !same(base, draft)
  useDraftIndicator('settings', keptDraft)
  const changedFields = new Set(changes.map((item) => item.fieldId))
  const changeCount = (group: Group) =>
    changes.filter((item) => sectionOf(item.fieldId) === group).length
  const changedSections = sections.filter((section) => changeCount(section.id) > 0)
  const libraryPageCount = Math.max(1, Math.ceil(draft.libraries.length / 20))
  const visibleLibraries = draft.libraries
    .map((library, index) => ({ library, index }))
    .slice(libraryPage * 20, libraryPage * 20 + 20)
  const availableProviderCapabilities = view.provider_capabilities.filter(
    (capability) => !draft.providers.some((provider) => provider.adapter === capability.adapter),
  )
  const locked = view.authority === 'file'
  const saved = (name: string | null) => view.document.libraries.find((item) => item.name === name)
  const importing = saved(importingName)
  const update = (change: (value: Document) => void) => {
    const next = clone(draft)
    change(next)
    setDraft(next)
    setStatus('idle')
    onEdited()
  }
  const setSecret = (fieldId: string, value: SecretWrite | undefined) => {
    setSecrets((current) => {
      if (value) return { ...current, [fieldId]: value }
      return Object.fromEntries(Object.entries(current).filter(([key]) => key !== fieldId))
    })
    setStatus('idle')
    onEdited()
  }
  const addProvider = (capability: SettingsView['provider_capabilities'][number]) => {
    setDraft((current) => {
      if (
        current.providers.some(
          (provider) =>
            provider.adapter === capability.adapter || provider.name === capability.name,
        )
      )
        return current
      const value = clone(current)
      value.providers.push(newProvider(capability))
      value.providers.sort((left, right) => left.name.localeCompare(right.name))
      switchSource(value, capability.name, true)
      return value
    })
    setStatus('idle')
    onEdited()
    // The button pressed is gone, so focus goes to what the source still needs.
    setFocusTarget(
      `provider.${capability.name}.${
        settingsProviderKeyless(capability.adapter)
          ? 'enabled'
          : capability.adapter === 'open_library'
            ? 'contact_email'
            : 'key'
      }`,
    )
  }
  // Opens the section, page and disclosure holding a field, then focuses it.
  const goTo = (fieldId: string) => {
    const group = sectionOf(fieldId)
    const library = draft.libraries.findIndex((item) => fieldId.startsWith(`library.${item.name}.`))
    if (library >= 0) setLibraryPage(Math.floor(library / 20))
    if (numberFields.some((field) => field.advanced && field.fieldId === fieldId))
      setAdvancedOpen(true)
    if (group !== active) void navigate({ search: { group } })
    setFocusTarget(fieldId)
  }
  useEffect(() => {
    if (focusTarget === null) return undefined
    const frame = requestAnimationFrame(() => {
      const target = document.getElementById(controlId(focusTarget))
      const control = target?.matches('input, button, select, textarea')
        ? target
        : (target?.querySelector<HTMLElement>('[aria-pressed="true"]') ??
          target?.querySelector<HTMLElement>('button:enabled, input'))
      control?.focus()
      setFocusTarget(null)
    })
    return () => cancelAnimationFrame(frame)
  }, [focusTarget, active, libraryPage])
  const save = () => {
    if (queryClient.isMutating({ mutationKey: saveKey })) return
    const first = errors[0]
    if (first) {
      setStatus('invalid')
      goTo(first.fieldId)
      return
    }
    setRecovery((current) => ({ ...current, saved: false, status: 'idle', refusal: '' }))
    mutation.mutate({
      submitted: draft,
      write: {
        expected_revision: base.revision,
        document: { ...draft, revision: base.revision + 1 },
        secrets: Object.values(secrets).filter(
          (item) => item.operation === 'clear' || (item.value?.length ?? 0) > 0,
        ),
      },
    })
  }
  const discard = () => {
    setDraft(clone(base))
    setSecrets({})
    setStatus('idle')
    setReviewing(false)
    setDiscardGeneration((generation) => generation + 1)
    setAnnouncement('All unsaved settings changes were discarded.')
    requestAnimationFrame(() => sectionHeading.current?.focus())
  }
  // A rebase that took the newer value for every edit leaves nothing to save,
  // so its notice sits on the page instead of in an otherwise empty tray.
  const settled = status === 'rebased' && !changed && Object.keys(secrets).length === 0
  const statusCopy =
    saving && status !== 'uncertain'
      ? 'Saving settings…'
      : status === 'continued'
        ? 'Earlier changes saved. Your later edits are still in this tab.'
        : status === 'uncertain'
          ? // Once the reload has ended, the message above the form says what is true.
            reloadEnded
            ? null
            : 'Checking what was saved…'
          : status === 'failed'
            ? settingsRefusalCopy(recovery, secretEdits)
            : status === 'stale'
              ? 'Settings changed elsewhere. Loading the newer values and keeping your changes.'
              : status === 'unconfirmed'
                ? 'Settings changed elsewhere, and the newer values could not be loaded. Save again.'
                : status === 'rebased' && settled
                  ? 'Settings changed elsewhere, and your edits now show the newer saved values. Nothing is left to save.'
                  : status === 'rebased'
                    ? conflicts
                      ? `Settings changed elsewhere. ${String(conflicts)} of your edits ${conflicts === 1 ? 'now shows the newer saved value' : 'now show the newer saved values'}, and your other changes were kept.`
                      : 'Settings changed elsewhere. Your changes were kept on top of the newer saved values.'
                    : status === 'invalid' || errors.length
                      ? `${String(errors.length)} ${errors.length === 1 ? 'value needs' : 'values need'} fixing before saving: ${errors[0]?.message ?? ''}`
                      : null
  useEffect(() => {
    if (status === 'rebased' || status === 'unconfirmed' || status === 'failed')
      statusTarget.current?.focus()
  }, [status])
  useEffect(() => {
    if (buildStale) statusReload.current?.focus()
  }, [buildStale])
  const recordRow = (fieldId: string) => ({
    fieldId,
    error: fieldError(fieldId),
    changed: changedFields.has(fieldId),
    locked,
  })
  const numberRow = (field: NumberField) => (
    <FieldRow
      key={field.fieldId}
      {...recordRow(field.fieldId)}
      title={field.label}
      description={field.description}
    >
      {locked ? (
        <strong>{numberWords(field, readNumber(draft, field.fieldId))}</strong>
      ) : (
        <span className="settings-number">
          <FieldInput
            fieldId={field.fieldId}
            error={fieldError(field.fieldId)}
            unit
            type="number"
            min={shownNumber(field, field.minimum)}
            max={field.maximum === undefined ? undefined : shownNumber(field, field.maximum)}
            step="any"
            value={shownNumber(field, readNumber(draft, field.fieldId))}
            onChange={(event) =>
              update((value) => {
                // Only an edit writes, and it writes whole base units, so an
                // untouched field keeps its stored value exactly.
                writeNumber(
                  value,
                  field.fieldId,
                  Math.round(Number(event.currentTarget.value) * unitFactor[field.unit]),
                )
              })
            }
          />
          <small id={unitId(field.fieldId)}>
            {field.unit}
            {sizeAside(field, readNumber(draft, field.fieldId)) === null
              ? ''
              : ` (${String(sizeAside(field, readNumber(draft, field.fieldId)))})`}
          </small>
        </span>
      )}
    </FieldRow>
  )
  const sectionNumbers = (group: Group, advanced: boolean) =>
    numberFields
      .filter(
        (field) => sectionOf(field.fieldId) === group && (field.advanced ?? false) === advanced,
      )
      .map(numberRow)
  // The restore point offer waits while its question is on the page, a delete
  // is sending or the row can only reload, and while an import links, since
  // the offer's Delete would leave the import's sheet. An earlier delete that
  // failed hides nothing: the restore point may still be kept.
  const rowState = restorePoint[0].kind
  const offerWaits =
    importBusy ||
    rowState === 'sending' ||
    rowState === 'stale' ||
    (rowState === 'confirming' && active === 'access')
  const currentSection = sections.find((section) => section.id === active) ?? sections[0]

  return (
    <section ref={routeSection} className="settings-route" data-route-focus tabIndex={-1}>
      <header className="settings-heading">
        <h1>Settings</h1>
      </header>
      <p className="sr-only" role="status">
        {announcement}
      </p>
      {locked ? (
        <section className="settings-file-banner" role="status">
          <strong>Set in /data/config.json</strong>
          <p>To change a locked value, edit the file and restart Mechanical Librarian.</p>
        </section>
      ) : null}
      {replaced === null || offerWaits ? null : (
        <RestorePointOffer
          http={http}
          replaced={replaced}
          onDelete={(revision) => {
            setReplaced(null)
            restorePoint[1]({ kind: 'confirming', revision, offered: true })
            if (active !== 'access') void navigate({ search: { group: 'access' } })
          }}
          onDismiss={() => {
            // The offer leaves the page, so focus goes to the section rather than the page.
            setReplaced(null)
            routeSection.current?.focus({ preventScroll: true })
          }}
        />
      )}
      {settled ? (
        <SavedNotice focusable ref={statusTarget}>
          {statusCopy}
        </SavedNotice>
      ) : null}
      <div className="settings-compact-sections">
        <Dropdown
          ariaLabel="Settings section"
          disabled={importBusy}
          value={active}
          options={sections.map((section) => ({
            value: section.id,
            label: changeCount(section.id)
              ? `${section.label} · ${String(changeCount(section.id))} changed`
              : section.label,
          }))}
          onChange={(group) => {
            const section = sections.find((item) => item.id === group)
            if (section) void navigate({ search: { group: section.id } })
          }}
        />
      </div>
      <div className="settings-editor">
        <nav className="settings-sidebar" aria-label="Settings sections">
          {sections.map((section) => (
            <button
              type="button"
              key={section.id}
              disabled={importBusy}
              aria-current={active === section.id ? 'page' : undefined}
              aria-describedby={
                changeCount(section.id) ? `settings-${section.id}-changes` : undefined
              }
              onClick={() => void navigate({ search: { group: section.id } })}
            >
              <span>
                <strong>{section.label}</strong>
                <small>{section.description}</small>
              </span>
              {changeCount(section.id) ? (
                <ChangeCount
                  id={`settings-${section.id}-changes`}
                  count={changeCount(section.id)}
                />
              ) : null}
            </button>
          ))}
        </nav>
        <div className="settings-sheet" key={discardGeneration}>
          <header>
            <h2 ref={sectionHeading} tabIndex={-1}>
              {currentSection?.label}
            </h2>
          </header>
          <div className="settings-fields">
            {active === 'connection'
              ? draft.connections.map((connection, index) => (
                  <div className="settings-record" key={connection.name}>
                    {draft.connections.length > 1 ? <h3>{connection.name}</h3> : null}
                    <FieldRow
                      {...recordRow(`connection.${connection.name}.endpoint`)}
                      title="Audiobookshelf endpoint"
                      description="https://host:13378"
                    >
                      {locked ? (
                        <span>{connection.endpoint}</span>
                      ) : (
                        <FieldInput
                          fieldId={`connection.${connection.name}.endpoint`}
                          error={fieldError(`connection.${connection.name}.endpoint`)}
                          type="text"
                          inputMode="url"
                          maxLength={2048}
                          value={connection.endpoint}
                          onChange={(event) =>
                            update((value) => {
                              const item = value.connections.at(index)
                              if (item) item.endpoint = event.currentTarget.value
                            })
                          }
                        />
                      )}
                    </FieldRow>
                    <FieldRow
                      {...recordRow(`connection.${connection.name}.browser_address`)}
                      title="Browser address"
                      description="Optional. Works link to their page in Audiobookshelf at this address, such as https://books.example.net."
                    >
                      {locked ? (
                        <span>{connection.browser_address ?? 'Not set'}</span>
                      ) : (
                        <FieldInput
                          fieldId={`connection.${connection.name}.browser_address`}
                          error={fieldError(`connection.${connection.name}.browser_address`)}
                          type="text"
                          inputMode="url"
                          maxLength={2048}
                          value={connection.browser_address ?? ''}
                          onChange={(event) =>
                            update((value) => {
                              const item = value.connections.at(index)
                              const address = event.currentTarget.value.trim()
                              // Unset is a missing key, as the saved document has it.
                              if (item && address) item.browser_address = address
                              else delete item?.browser_address
                            })
                          }
                        />
                      )}
                    </FieldRow>
                    <FieldRow
                      {...recordRow(`connection.${connection.name}.key`)}
                      group={!locked}
                      title="Access key"
                    >
                      {locked ? (
                        <strong>
                          {view.secrets.find(
                            (item) => item.field_id === `connection.${connection.name}.key`,
                          )?.indicator ?? 'Not configured'}
                        </strong>
                      ) : (
                        <SettingsSecret
                          key={view.document.revision}
                          saving={saving}
                          fieldId={`connection.${connection.name}.key`}
                          label="Audiobookshelf access key"
                          error={fieldError(`connection.${connection.name}.key`)}
                          view={view}
                          pending={secrets[`connection.${connection.name}.key`]}
                          onChange={(value) =>
                            setSecret(`connection.${connection.name}.key`, value)
                          }
                        />
                      )}
                    </FieldRow>
                  </div>
                ))
              : null}
            {active === 'providers' ? (
              <>
                {draft.providers.length === 0 ? (
                  <div className="settings-empty">
                    <p>
                      {locked ? 'No metadata sources.' : 'No metadata sources yet. Add one below.'}
                    </p>
                  </div>
                ) : null}
                {draft.providers.map((provider, index) => {
                  const secretId = `provider.${provider.name}.key`
                  const label = providerLabel(provider.adapter)
                  return (
                    <div className="settings-record" key={provider.name}>
                      <h3>
                        {label} <code>{provider.name}</code>
                      </h3>
                      <FieldRow
                        {...recordRow(`provider.${provider.name}.enabled`)}
                        group
                        title="Use this source"
                        description="Off also removes it from every library that uses it."
                      >
                        {locked ? (
                          <strong>{onOffWord(provider.enabled)}</strong>
                        ) : (
                          <SegmentedControl
                            id={controlId(`provider.${provider.name}.enabled`)}
                            label={`Use ${label}`}
                            describedBy={descriptionId(`provider.${provider.name}.enabled`)}
                            options={offOn}
                            value={provider.enabled ? 'on' : 'off'}
                            onChange={(choice) =>
                              update((value) => switchSource(value, provider.name, choice === 'on'))
                            }
                          />
                        )}
                      </FieldRow>
                      {hasCoverSwitch(provider) ? (
                        <FieldRow
                          {...recordRow(`provider.${provider.name}.cover_enabled`)}
                          group
                          title="Cover evidence"
                          description="Adds this source’s cover image to the covers considered for each work."
                        >
                          {locked ? (
                            <strong>{onOffWord(provider.cover_enabled)}</strong>
                          ) : (
                            <SegmentedControl
                              id={controlId(`provider.${provider.name}.cover_enabled`)}
                              label={`${label} cover evidence`}
                              describedBy={descriptionId(`provider.${provider.name}.cover_enabled`)}
                              options={offOn}
                              value={provider.cover_enabled ? 'on' : 'off'}
                              disabled={!provider.enabled}
                              onChange={(choice) =>
                                update((value) => {
                                  const item = value.providers.at(index)
                                  if (item && hasCoverSwitch(item))
                                    item.cover_enabled = choice === 'on'
                                })
                              }
                            />
                          )}
                        </FieldRow>
                      ) : null}
                      {provider.adapter === 'audible_catalog' ? (
                        <FieldRow title="Marketplace order" managed locked={locked}>
                          <strong>{provider.marketplaces.join(', ')}</strong>
                        </FieldRow>
                      ) : null}
                      {settingsProviderKeyless(provider.adapter) ? null : 'contact_email' in
                        provider ? (
                        <FieldRow
                          {...recordRow(`provider.${provider.name}.contact_email`)}
                          title="Contact email"
                          description="Sent to Open Library with each lookup, as it asks."
                        >
                          {locked ? (
                            <span>{provider.contact_email ?? 'Not configured'}</span>
                          ) : (
                            <FieldInput
                              fieldId={`provider.${provider.name}.contact_email`}
                              error={fieldError(`provider.${provider.name}.contact_email`)}
                              type="email"
                              maxLength={254}
                              value={provider.contact_email ?? ''}
                              onChange={(event) =>
                                update((value) => {
                                  const item = value.providers[index]
                                  if (item && 'contact_email' in item)
                                    item.contact_email = event.currentTarget.value || null
                                })
                              }
                            />
                          )}
                        </FieldRow>
                      ) : (
                        <FieldRow {...recordRow(secretId)} group={!locked} title="API key">
                          {locked ? (
                            <strong>
                              {view.secrets.find((item) => item.field_id === secretId)?.indicator ??
                                'Not configured'}
                            </strong>
                          ) : (
                            <SettingsSecret
                              key={view.document.revision}
                              saving={saving}
                              fieldId={secretId}
                              label={`${label} API key`}
                              error={fieldError(secretId)}
                              view={view}
                              pending={secrets[secretId]}
                              onChange={(value) => setSecret(secretId, value)}
                            />
                          )}
                          <a
                            href={
                              provider.adapter === 'google_books'
                                ? 'https://developers.google.com/books/docs/v1/using'
                                : 'https://hardcover.app/account/api'
                            }
                            target="_blank"
                            rel="noreferrer"
                          >
                            Get a {label} key
                          </a>
                        </FieldRow>
                      )}
                      {provider.enabled && !locked ? (
                        <SourceLibraries
                          source={provider}
                          libraries={draft.libraries}
                          saved={base.libraries}
                          onToggle={(name, ticked) =>
                            update((value) => {
                              const item = value.libraries.find((library) => library.name === name)
                              if (item) tickSource(item, provider.name, ticked)
                            })
                          }
                        />
                      ) : null}
                    </div>
                  )
                })}
                {availableProviderCapabilities.length ? (
                  <section
                    className="settings-capabilities"
                    aria-label="Available metadata sources"
                  >
                    <h3>Add a metadata source</h3>
                    <div>
                      {availableProviderCapabilities.map((capability) => (
                        <button
                          type="button"
                          key={capability.name}
                          disabled={locked}
                          onClick={() => addProvider(capability)}
                        >
                          Add {capability.label}
                        </button>
                      ))}
                    </div>
                  </section>
                ) : null}
              </>
            ) : null}
            {active === 'libraries' && importing ? (
              <IdentifierImportSheet
                connection={importing.connection}
                library={importing.name}
                label={importing.display_name ?? importing.name}
                onBusy={setImportBusy}
                onBack={() => {
                  setImporting(null)
                  setFocusTarget(`library.${importing.name}.identifier_import`)
                }}
              />
            ) : null}
            {active === 'libraries' && !importing ? (
              <>
                {visibleLibraries.map(({ library, index }) => (
                  <div className="settings-record" key={library.name}>
                    <h3>{library.display_name ?? library.name}</h3>
                    <div className="settings-record-meta">
                      <Disclosure summary="Identifiers and mount">
                        <ul>
                          <li>
                            Local identifier: <code>{library.name}</code>
                          </li>
                          <li>
                            Connection: <code>{library.connection}</code>
                          </li>
                          <li>
                            Media mount: {library.mount ?? 'none'} (managed by your deployment)
                          </li>
                        </ul>
                      </Disclosure>
                    </div>
                    <FieldRow
                      {...recordRow(`library.${library.name}.library_id`)}
                      title="Audiobookshelf library ID"
                    >
                      {locked ? (
                        <span>{library.library_id}</span>
                      ) : (
                        <FieldInput
                          fieldId={`library.${library.name}.library_id`}
                          error={fieldError(`library.${library.name}.library_id`)}
                          maxLength={128}
                          value={library.library_id}
                          onChange={(event) =>
                            update((value) => {
                              const item = value.libraries.at(index)
                              if (item) item.library_id = event.currentTarget.value
                            })
                          }
                        />
                      )}
                    </FieldRow>
                    <FieldRow
                      {...recordRow(`library.${library.name}.provider_connections`)}
                      group
                      title="Sources"
                    >
                      {locked ? (
                        <strong>
                          {library.provider_connections.length
                            ? library.provider_connections.join(', ')
                            : 'No sources'}
                        </strong>
                      ) : draft.providers.some((provider) => provider.enabled) ? (
                        <fieldset
                          className="settings-choice"
                          id={controlId(`library.${library.name}.provider_connections`)}
                          aria-describedby={descriptionId(
                            `library.${library.name}.provider_connections`,
                          )}
                        >
                          <legend>Sources for {library.display_name ?? library.name}</legend>
                          {draft.providers
                            .filter((provider) => provider.enabled)
                            .map((provider) => (
                              <label key={provider.name}>
                                <input
                                  type="checkbox"
                                  checked={library.provider_connections.includes(provider.name)}
                                  onChange={(event) =>
                                    update((value) => {
                                      const item = value.libraries.at(index)
                                      if (item)
                                        tickSource(item, provider.name, event.currentTarget.checked)
                                    })
                                  }
                                />
                                {providerLabel(provider.adapter)}
                              </label>
                            ))}
                        </fieldset>
                      ) : (
                        <p className="settings-empty-associations">
                          Turn on a metadata source to use it here.
                        </p>
                      )}
                    </FieldRow>
                    <FieldRow
                      {...recordRow(`library.${library.name}.languages`)}
                      group
                      title="Languages"
                      description="First is preferred. Changing this prepares the library again."
                    >
                      <LibraryLanguages
                        fieldId={`library.${library.name}.languages`}
                        title={library.display_name ?? library.name}
                        languages={library.languages}
                        locked={locked}
                        onChange={(next, focus) => {
                          update((value) => {
                            const item = value.libraries.at(index)
                            if (item) item.languages = next
                          })
                          if (focus !== null) setFocusTarget(focus)
                        }}
                      />
                    </FieldRow>
                    {/* Saved libraries only, in either settings mode (#1478). */}
                    {saved(library.name) ? (
                      <IdentifierImportEntry
                        id={controlId(`library.${library.name}.identifier_import`)}
                        onOpen={() => setImporting(library.name)}
                      />
                    ) : null}
                  </div>
                ))}
                {libraryPageCount > 1 ? (
                  <nav className="settings-pagination" aria-label="Library settings pages">
                    <button
                      type="button"
                      disabled={libraryPage === 0}
                      onClick={() => setLibraryPage((value) => Math.max(0, value - 1))}
                    >
                      Previous libraries
                    </button>
                    <span>
                      Page {libraryPage + 1} of {libraryPageCount}
                    </span>
                    <button
                      type="button"
                      disabled={libraryPage + 1 === libraryPageCount}
                      onClick={() =>
                        setLibraryPage((value) => Math.min(libraryPageCount - 1, value + 1))
                      }
                    >
                      Next libraries
                    </button>
                  </nav>
                ) : null}
              </>
            ) : null}
            {active === 'reviewer' ? (
              <>
                <p className="settings-immediate">
                  Changes here apply at once and are not part of Save settings.
                </p>
                <ReviewerAccessPanel http={http} onKeyReplaced={() => setReplaced('key')} />
              </>
            ) : null}
            {active === 'background' ? (
              <>
                {sectionNumbers('background', false)}
                <details
                  className="settings-advanced"
                  open={advancedOpen}
                  onToggle={(event) => setAdvancedOpen(event.currentTarget.open)}
                >
                  <summary>
                    Response and file size limits
                    {numberFields.some(
                      (field) => field.advanced && changedFields.has(field.fieldId),
                    ) ? (
                      <small> · changed</small>
                    ) : null}
                  </summary>
                  {sectionNumbers('background', true)}
                </details>
              </>
            ) : null}
            {active === 'access' ? (
              <>
                {locked ? null : (
                  <OwnerPasswordSettings
                    http={http}
                    form={passwordForm}
                    onChanged={() => setReplaced('password')}
                  />
                )}
                <OtherBrowsersSettings http={http} state={otherBrowsers} />
                <RestorePointSettings http={http} state={restorePoint} />
                {sectionNumbers('access', false)}
                <FieldRow
                  {...recordRow('server.diagnostic_timings_enabled')}
                  group
                  title="Diagnostic timings"
                  description="Records how long each processing stage takes, for troubleshooting."
                >
                  {locked ? (
                    <strong>{onOffWord(draft.server.diagnostic_timings_enabled)}</strong>
                  ) : (
                    <SegmentedControl
                      id={controlId('server.diagnostic_timings_enabled')}
                      label="Diagnostic timings"
                      describedBy={descriptionId('server.diagnostic_timings_enabled')}
                      options={offOn}
                      value={draft.server.diagnostic_timings_enabled ? 'on' : 'off'}
                      onChange={(choice) =>
                        update((value) => {
                          value.server.diagnostic_timings_enabled = choice === 'on'
                        })
                      }
                    />
                  )}
                </FieldRow>
              </>
            ) : null}
            {active === 'appearance' ? (
              <>
                <FieldRow {...recordRow('reduced_motion')} group title="Motion">
                  {locked ? (
                    <strong>{motionWord(draft.reduced_motion)}</strong>
                  ) : (
                    <SegmentedControl
                      id={controlId('reduced_motion')}
                      label="Motion"
                      describedBy={descriptionId('reduced_motion')}
                      options={[
                        { value: 'follow_system', label: 'Follow system' },
                        { value: 'always_reduced', label: 'Always reduced' },
                      ]}
                      value={draft.reduced_motion}
                      onChange={(choice) =>
                        update((value) => {
                          value.reduced_motion = choice
                        })
                      }
                    />
                  )}
                </FieldRow>
                <FieldRow fieldId="theme" group title="Theme" description="Saved in this browser.">
                  <div className="settings-theme">
                    <SegmentedControl
                      id={controlId('theme')}
                      label="Theme"
                      describedBy={descriptionId('theme')}
                      options={[
                        { value: 'system', label: 'Follow system' },
                        { value: 'light', label: 'Light' },
                        { value: 'dark', label: 'Dark' },
                      ]}
                      value={themeChoice}
                      onChange={chooseTheme}
                    />
                  </div>
                </FieldRow>
              </>
            ) : null}
          </div>
        </div>
      </div>
      <RunningBuild running={view.running} />
      {!locked &&
      (changed || buildStale || errors.length > 0 || (status !== 'idle' && !settled) || saving) ? (
        <FinishTray
          label="Unsaved settings"
          className="settings-tray"
          summary={
            <>
              <strong>
                {changed
                  ? `${String(changes.length)} unsaved ${changes.length === 1 ? 'change' : 'changes'}`
                  : 'No unsaved changes'}
              </strong>
              {changed ? (
                <span>
                  {changedSections.map((item) => item.label).join(', ')}
                  {keptDraft && !secretEdits && !saving && status !== 'continued'
                    ? ' · Draft kept in this tab'
                    : ''}
                </span>
              ) : null}
              {buildStale ? (
                <StaleBuildRead
                  lead="Settings were not saved. Reloading discards your unsaved changes."
                  ref={statusReload}
                />
              ) : statusCopy ? (
                <p
                  ref={statusTarget}
                  tabIndex={-1}
                  className={`settings-tray-status${
                    ['failed', 'uncertain', 'stale', 'unconfirmed', 'invalid'].includes(status) ||
                    (errors.length > 0 && status === 'idle')
                      ? ' is-problem'
                      : ''
                  }`}
                  role={
                    (status === 'idle' || status === 'continued') && !errors.length
                      ? 'status'
                      : 'alert'
                  }
                >
                  {statusCopy}
                </p>
              ) : null}
              {changed ? (
                <button
                  type="button"
                  className="settings-review-toggle"
                  aria-expanded={reviewing}
                  aria-controls="settings-change-review"
                  onClick={() => setReviewing((value) => !value)}
                >
                  {reviewing ? 'Hide changes' : 'Review changes'}
                </button>
              ) : null}
            </>
          }
          actions={
            <>
              <button
                type="button"
                disabled={(!changed && Object.keys(secrets).length === 0) || saving}
                onClick={discard}
              >
                Discard all
              </button>
              <Button
                variant="primary"
                type="button"
                disabled={!changed || saving || saveBlocked || buildStale}
                onClick={save}
              >
                {saving ? 'Saving…' : 'Save settings'}
              </Button>
            </>
          }
        >
          {reviewing && changed ? (
            <ul id="settings-change-review" className="settings-change-review">
              {changes.map((item) => (
                <li key={`${item.fieldId}:${item.label}`}>
                  <button type="button" onClick={() => goTo(item.fieldId)}>
                    <small>{sectionLabel(sectionOf(item.fieldId))}</small>
                    <strong>{item.label}</strong>
                  </button>
                  <span>
                    <del>{item.before}</del>
                    <span aria-hidden="true"> → </span>
                    <span className="sr-only"> becomes </span>
                    <ins>{item.after}</ins>
                  </span>
                </li>
              ))}
            </ul>
          ) : null}
        </FinishTray>
      ) : null}
    </section>
  )
}
