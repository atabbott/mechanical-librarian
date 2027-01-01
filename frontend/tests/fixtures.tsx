// Shared route-test fixtures: the synthetic views every route cohort renders,
// the fake `ReviewHttp` they compose, and the memory-history render helper.

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { RouterProvider, createMemoryHistory } from '@tanstack/react-router'
import { act, render, screen } from '@testing-library/react'
import type userEvent from '@testing-library/user-event'
import { vi } from 'vitest'

import type {
  AttentionItemView,
  ActivityConsentView,
  ActivityDisplayView,
  ActivityView,
  AppearanceView,
  CaseDetailView,
  CoverTab,
  DecisionAcknowledgementView,
  DuplicatesMatch,
  LibraryProgressView,
  LibraryView,
  OwnerLinkView,
  PolicyStateView,
  PreparationView,
  ReviewHttp,
  ReviewerSpendingView,
  WritePlanView,
  PreviewPostureView,
  PreviewSampleView,
  TasteProfileView,
} from '../src/api/http'
import { mapActivity, mapCaseDetail, mapEvidence, mapHistory } from '../src/api/http'
import { responseDecoders } from '../src/generated/review-decoders'
import type { LiveStreamState, LiveUpdate, LiveUpdateStream } from '../src/liveUpdates'
import { createApplicationRouter } from '../src/router'

// A case-detail family document as the client reads it: the generated decoder
// first, which throws a `DecodeFailure` for what the schema refuses, then the
// mapper's named checks (#1688).
export const readCaseDetail = (document: unknown) =>
  mapCaseDetail(responseDecoders['GET /api/v1/review-cases/{review_case_id}']['200'](document, ''))
export const readEvidence = (document: unknown) =>
  mapEvidence(
    responseDecoders['GET /api/v1/review-cases/{review_case_id}/evidence']['200'](document, ''),
  )
export const readHistory = (document: unknown) =>
  mapHistory(
    responseDecoders['GET /api/v1/review-cases/{review_case_id}/history']['200'](document, ''),
  )

// An Activity document as the client reads it: decoded, then the mapper's
// named check (#1691).
export const readActivity = (document: unknown) =>
  mapActivity(responseDecoders['GET /api/v1/activity']['200'](document, ''))

/** A synthetic committed owner decision and its exact postcommit readback. */
export const recordedAcknowledgement = (
  before: CaseDetailView,
  acknowledgement: Omit<Extract<DecisionAcknowledgementView, { actor: string }>, 'confirmation'>,
): DecisionAcknowledgementView => ({
  ...acknowledgement,
  confirmation: {
    status: 'confirmed',
    case: {
      ...before,
      fields: before.fields.map((field) =>
        field.destination === acknowledgement.destination
          ? {
              ...field,
              needsAttention: false,
              humanDecision: {
                ...acknowledgement,
                outcome: acknowledgement.outcome,
              },
            }
          : field,
      ),
    },
  },
})

export const library: LibraryView = {
  lens: 'all',
  listing: { packages: 0, reports: 0, works: 0 },
  page: 1,
  counts: { attention: 1, all: 1, clear: 0, notMatched: 0, failed: 0, flagged: 0, new: 0 },
  works: [
    {
      id: 'case-1',
      reviewCaseId: 'case-1',
      workId: 'library_work_1',
      summary: null,
      title: 'A Book',
      authors: [],
      library: 'Books',
      mediaKind: 'epub',
      attentionCount: 1,
      pinnedCount: 0,
      attention: 'needs_attention',
      detailUrl: '/review/case-1',
      detailKind: 'case' as const,
      preparation: null,
      preparationOutcomes: [],
      valueFlags: [],
      // Find this book is not offered unless a test says so, as `unofferedLinkView` (#1477).
      findOffered: false,
      link: null,
    },
  ],
}

// Library progress over the same one work as `library` (#1335).
export const libraryProgress: LibraryProgressView = {
  totals: library.counts,
  libraries: [
    {
      connection: 'primary',
      library: 'books',
      libraryDisplayName: 'Books',
      counts: library.counts,
    },
  ],
  fields: [{ destination: 'title', needYou: 1 }],
}

export const detail: CaseDetailView = {
  recordingIdentityBasis: null,
  recordingAdmissionBasis: null,
  audiobookReviewScope: null,
  id: 'case-1',
  current: true,
  checking: false,
  checkGivenUp: false,
  linkPending: null,
  target: {
    connection: 'local',
    library: 'Books',
    item: 'internal-item-1',
    mediaKind: 'epub',
    title: 'A Book',
  },
  title: 'A Book',
  authors: [],
  comparisonNotices: [],
  mediaHealth: [],
  sidecarsSetAside: [],
  writesConsented: false,
  fields: [
    {
      classification: 'needs_attention',
      classificationCause: 'review_needed',
      classificationReason: 'This field needs your choice.',
      destination: 'title',
      decisionActions: ['keep_current', 'accept'],
      editable: true,
      disposition: 'propose_change',
      effectCapability: 'unavailable',
      needsAttention: true,
      navigationRole: 'attention',
      manualHold: false,
      manualReturnRequested: false,
      manualReturnFailed: false,
      resumeFailed: false,
      askedAgain: null,
      currentValue: 'Old title',
      currentRaw: 'Old title',
      proposedValues: [{ kind: 'text', value: 'New title' }],
      choiceContexts: [],
      proposalId: 'proposal-1',
      targetFingerprint: 'fingerprint-1',
      offerDigest: 'offer-digest',
      humanDecision: null,
      automaticDecision: null,
      automaticWithheldReason: null,
      automaticWithheldCondition: null,
      notices: [],
      provenance: [],
      preservationOnly: false,
      corroborationSources: [],
      pin: null,
      pinControl: null,
    },
  ],
}

/** What the narrow consent read returns for the Activity page `view` states. */
export const consentOf = ({
  backup_ready,
  capabilities,
  configured_libraries,
  lapsed_consents,
  paused,
  waiting,
}: ActivityView): ActivityConsentView => ({
  backup_ready,
  capabilities,
  configured_libraries,
  lapsed_consents,
  paused,
  waiting,
})

export const activity = (
  value: Partial<Omit<ActivityDisplayView, 'events'>> & {
    events?: readonly Partial<ActivityDisplayView['events'][number]>[]
  } = {},
): ActivityView => {
  const { events = [], ...rest } = value
  return {
    schema_version: 'continuous-field-activity-v9',
    backup_ready: null,
    owner_action_required: 0,
    paused: false,
    configured_libraries: [],
    consented_libraries: [],
    enabled_libraries: [],
    capabilities: [],
    counts: {},
    example: null,
    lapsed_consents: [],
    last_failure: null,
    writes_failing: false,
    current_waiting: null,
    waiting: {
      applying: 0,
      awaiting_permission: 0,
      awaiting_preparation: 0,
      held_for_recovery: 0,
      retrying: 0,
      scheduled: 0,
    },
    ledger: {
      event_type: 'all',
      page: 1,
      page_count: 1,
      page_size: 25,
      query: null,
      range_days: 30,
      total: events.length,
    },
    prepared: { automatic: 0, human: 0, total: 0, stale_manifest: 0 },
    provider_recovery: [],
    suspensions: [],
    ...rest,
    // Captured from the real projection in tests/support/activity_seed.py rather
    // than written by hand. The previous defaults were the API schema's absent-field
    // fallbacks ('Recorded', 'Recorded field'), which no producer emits: the
    // application always derives field_label from the destination. That made a row
    // no backend can produce the baseline every component test was measured against.
    events: events.map((event, index) => {
      const eventId = event.event_id ?? `effect_event_${String(index).padStart(64, '0')}`
      return {
        event_id: eventId,
        event_type: 'review',
        category: 'owner',
        occurredAt: 1786000000,
        applicationReason: null,
        change: 'Not set \u2192 9780060512750',
        change_detail: 'Set ISBN from Not set to 9780060512750',
        field_label: 'ISBN',
        identifier_import_id: null,
        policy_changes: [],
        evidence: [
          { label: 'Previous value', value: 'Not set' },
          { label: 'New value', value: '9780060512750' },
          { label: 'Chosen by', value: 'Library owner' },
          { label: 'Confirmed in Audiobookshelf', value: 'Confirmed as 9780060512750' },
        ],
        author_label: 'Author details are not recorded',
        destination: 'isbn',
        diagnostic: null,
        failure: null,
        library: 'books',
        note: null,
        occurred_at: 1785742465,
        origin: 'human',
        state: 'verified',
        transition_id: null,
        work_id: 'book-1',
        work_label: 'Paper Moons: Larkspur',
        ...event,
        change_id: event.change_id ?? eventId,
        check_group: event.check_group ?? null,
      }
    }),
  }
}

// Representative inert operation entries; no fixture entry grants authority.
export const inertAudiobookQualification: PolicyStateView['audiobook_qualification'] = [
  {
    automatic_available: false,
    destination: 'asin',
    field: 'asin',
    identity: 'asin:preserve_exact:audiobook_asin_fill',
    operation: 'fill',
    option: 'preserve_exact',
    record_sha256: null,
  },
  {
    automatic_available: false,
    destination: 'narrators',
    field: 'contributor_names',
    identity: 'contributor_names:canonical:audiobook_narrators_fill',
    operation: 'fill',
    option: 'canonical',
    record_sha256: null,
  },
  {
    automatic_available: false,
    destination: 'series',
    field: 'series',
    identity: 'series:primary_narrative:audiobook_series_fill',
    operation: 'fill',
    option: 'primary_narrative',
    record_sha256: null,
  },
]

// The write plan a readiness check finds: one owner-chosen group per field
// with prepared changes, its count only, so its total is those counts (#1336).
export const writePlan = (data: ActivityView): WritePlanView => {
  const groups = data.capabilities.flatMap((library) =>
    library.destinations
      .filter((destination) => destination.prepared > 0)
      .map((destination) => ({
        library: library.library,
        destination: destination.destination,
        kind: 'human' as const,
        count: destination.prepared,
        rows: [],
      })),
  )
  return { total: groups.reduce((sum, group) => sum + group.count, 0), groups }
}

export const permissionReadiness = (data: ActivityView, backupReady: boolean | null = true) => ({
  backup_ready: backupReady,
  configured_libraries: data.configured_libraries,
  capabilities: data.capabilities,
  prepared: data.prepared,
  plan: writePlan(data),
})

// An idle preparation view with every field the decoder requires. A case
// spreads it and states only the fields it reads.
export const idlePreparation: PreparationView = {
  schema_version: 'review-preparation-v3',
  recovery_required: false,
  active: false,
  actionable: false,
  paused: false,
  first_boot: false,
  first_boot_complete: false,
  first_boot_works: null,
  libraries: [],
  connections: [],
  presentation: null,
  provider_throttling: null,
  reviewer_pauses: [],
  reviewer_limits: [],
}
// How the fake's `previewPolicy` and `activatePolicy` reach `policyCommand`
// (below): by path, outside the typed union, for tests only.
type ScriptedPolicyCommand = (path: string, body?: unknown) => Promise<never>
// Covers → Taste profile before any build: configured, nothing chosen yet.
export const tasteProfile: TasteProfileView = {
  schema_version: 'review-taste-profile-v5',
  configured: true,
  chosen: 0,
  since_upgrade: false,
  required: 25,
  daily_limit: 8,
  build: null,
  profile: null,
  versions: [],
  judge: { configured: false, daily_limit: 5000, stopped: null, retry_after: null, failed: 0 },
  confirmed: { confirmed: 0, suggested: 0 },
  automatic_available: false,
}
// Find this book is not offered unless a test says so (#1477).
export const unofferedLinkView: OwnerLinkView = {
  offered: false,
  sources: [],
  prefill: { title: null, authors: [], isbn: null, asin: null },
  link: null,
  schema_version: 'owner-link-view-v3',
}
// No monthly limit and nothing spent this month (ADR-0120).
export const noLimitSpending: ReviewerSpendingView = {
  revision: 0,
  limit: null,
  month: '2026-12',
  used: 0,
  left: null,
  unconfirmed: { questions: 0, amount: 0 },
  unpriced_questions: 0,
  unpriced_tasks: [],
  reached: null,
  read: null,
  waiting: null,
  estimates: [],
  taste: { build: null, suggestions_held: false },
}
export const createHttp = (): ReviewHttp => ({
  getOwnerLinkView: vi.fn(async () => unofferedLinkView),
  searchOwnerLink: vi.fn(async () => {
    throw new Error('not configured')
  }),
  chooseOwnerLink: vi.fn(async () => {
    throw new Error('not configured')
  }),
  withdrawOwnerLink: vi.fn(async () => {
    throw new Error('not configured')
  }),
  previewIdentifiers: vi.fn(async () => {
    throw new Error('not configured')
  }),
  getIdentifierPreviewStatus: vi.fn(async () => {
    throw new Error('not configured')
  }),
  importIdentifiers: vi.fn(async () => {
    throw new Error('not configured')
  }),
  getIdentifierImport: vi.fn(async () => {
    throw new Error('not configured')
  }),
  withdrawIdentifierImport: vi.fn(async () => {
    throw new Error('not configured')
  }),
  getReportDetail: vi.fn(async () => {
    throw new Error('not configured')
  }),
  getAppearance: vi.fn(async (): Promise<AppearanceView> => ({ reduced_motion: 'follow_system' })),
  getSettings: vi.fn(async () => {
    throw new Error('not configured')
  }),
  writeSettings: vi.fn(async () => {
    throw new Error('not configured')
  }),
  getReviewerAccess: vi.fn(async () => {
    throw new Error('not configured')
  }),
  refreshOpenRouter: vi.fn(async () => {
    throw new Error('not configured')
  }),
  testDescriptionModel: vi.fn(async () => {
    throw new Error('not configured')
  }),
  testTasteModel: vi.fn(async () => {
    throw new Error('not configured')
  }),
  configureOpenRouter: vi.fn(async () => {
    throw new Error('not configured')
  }),
  clearOpenRouter: vi.fn(async () => {
    throw new Error('not configured')
  }),
  getReviewerLabAccess: vi.fn(async () => {
    throw new Error('not configured')
  }),
  getReviewerSpending: vi.fn(async () => noLimitSpending),
  askUntilTheLimit: vi.fn(async () => {
    throw new Error('not used')
  }),
  setMonthlyLimit: vi.fn(async () => {
    throw new Error('not configured')
  }),
  configureLab: vi.fn(async () => {
    throw new Error('not configured')
  }),
  clearLab: vi.fn(async () => {
    throw new Error('not configured')
  }),
  selectReviewer: vi.fn(async () => {
    throw new Error('not configured')
  }),
  getLibrary: vi.fn(async () => library),
  getLibraryProgress: vi.fn(async () => libraryProgress),
  getAttention: vi.fn(async () => ({ total: 0, items: [] })),
  getCovers: vi.fn(async (view: CoverTab) => ({
    counts: { decide: 0, kept: 0, switched: 0, all: 0 },
    items: [],
    next_cursor: null,
    page: 1,
    previous_cursor: null,
    query: null,
    schema_version: 'review-covers-v5' as const,
    show_options: view === 'switched' ? { reasons: [], versions: [] } : null,
    view,
  })),
  getDuplicates: vi.fn(async (match: DuplicatesMatch) => ({
    schema_version: 'review-duplicates-v2' as const,
    match,
    groups: [],
    pairs: [],
    resolved: [],
    left_out: 0,
    no_main_file: 0,
    comparison: 'none' as const,
    unread_files: 0,
  })),
  getNameVariants: vi.fn(async () => ({
    schema_version: 'review-name-variants-v1' as const,
    libraries: [],
  })),
  getNameGroups: vi.fn(
    async (at: { connection: string; library: string; role: 'authors' | 'narrators' }) => ({
      schema_version: 'review-name-variants-v1' as const,
      ...at,
      groups: [],
      total_groups: 0,
      total_works: 0,
      next_cursor: null,
      previous_cursor: null,
    }),
  ),
  getGenreList: vi.fn(async () => ({
    schema_version: 'review-genre-list-v1' as const,
    library: null,
    libraries: [],
    revision: 0,
    owner_rows: 0,
    genres: [],
    names: [],
    unknown: { total: 0, names: [], cursor: null },
  })),
  getGenreUnknown: vi.fn(async (at: { library: string }) => ({
    schema_version: 'review-genre-unknown-v1' as const,
    library: at.library,
    revision: 0,
    total: 0,
    names: [],
    cursor: null,
  })),
  searchGenres: vi.fn(async (at: { library: string }) => ({
    schema_version: 'review-genre-search-v1' as const,
    library: at.library,
    revision: 0,
    genres: [],
    names: [],
    names_total: 0,
    exact_genre_id: null,
    exact_token: null,
  })),
  getGenreWorks: vi.fn(async (at: { library: string }) => ({
    schema_version: 'review-genre-works-v2' as const,
    library: at.library,
    total: 0,
    works: [],
    apply: null,
  })),
  changeGenreList: vi.fn(async (change: { library: string; revision: number }) => ({
    schema_version: 'genre-list-change-v1' as const,
    library: change.library,
    revision: change.revision + 1,
    replayed: false,
    restarted: 0,
  })),
  applyGenreAnswer: vi.fn(async () => {
    throw new Error('not configured')
  }),
  retryGenreApplication: vi.fn(async () => {
    throw new Error('not configured')
  }),
  getFileHealth: vi.fn(async () => ({ counts: [], works: 0, total: 0, page: 1, items: [] })),
  getFileCensus: vi.fn(async () => ({
    schema_version: 'review-file-census-v1' as const,
    page: 1,
    total: 0,
    listed: 0,
    mounts: [],
    files: [],
  })),
  getNameWorks: vi.fn(
    async (at: { connection: string; library: string; role: 'authors' | 'narrators' }) => ({
      schema_version: 'review-name-variants-v1' as const,
      connection: at.connection,
      library: at.library,
      role: at.role,
      form: null,
      works: [],
      total: 0,
      next_cursor: null,
      previous_cursor: null,
    }),
  ),
  getCoverCalibration: vi.fn(async () => ({
    items: [],
    schema_version: 'review-cover-calibration-v3' as const,
  })),
  getTasteProfile: vi.fn(async () => tasteProfile),
  getTastePreview: vi.fn(async () => ({
    schema_version: 'review-taste-preview-v1' as const,
    version: 1,
    checked: 0,
    found: [],
    state: 'done' as const,
    rerun: false,
  })),
  retryTasteBuild: vi.fn(async () => tasteProfile),
  retryTasteJudge: vi.fn(async () => tasteProfile),
  editTasteRule: vi.fn(async () => tasteProfile),
  getCaseDetail: vi.fn(async () => detail),
  getCaseSuccessor: vi.fn(async () => null),
  getEvidence: vi.fn(async () => ({ items: [], missingLineageCount: 0, sourceLedger: [] })),
  getHistory: vi.fn(async () => ({ items: [] })),
  retryCoverConsideration: vi.fn(async () => {
    throw new Error('not configured')
  }),
  getPreparation: vi.fn(async (): Promise<PreparationView> => idlePreparation),
  preparationAction: vi.fn(async (): Promise<PreparationView> => idlePreparation),
  dismissPreparation: vi.fn(async (): Promise<PreparationView> => idlePreparation),
  getUpgradeNotice: vi.fn(async () => ({
    schema_version: 'upgrade-notice-v6' as const,
    notice: null,
  })),
  dismissUpgradeNotice: vi.fn(async () => undefined),
  getRestorePoint: vi.fn(async () => ({ revision: null, deletes_at: null })),
  deleteRestorePoint: vi.fn(async () => undefined),
  retryProviderRecovery: vi.fn(async () => {
    throw new Error('not configured')
  }),
  recordDecision: vi.fn<ReviewHttp['recordDecision']>(async (caseId, command) =>
    recordedAcknowledgement(
      { ...detail, id: caseId },
      {
        invalidation_sequences: [],
        schema_version: 'human-decision-ack-v2' as const,
        actor: 'owner',
        application: 'apply' as const,
        application_reason: null,
        decision_id: 'decision-1',
        destination: command.destination,
        occurred_at: 1,
        outcome: command.outcome,
        proposal_id: command.proposalId,
        review_case_id: caseId,
        selected_value: command.selectedValue ?? null,
        target_fingerprint: command.targetFingerprint,
      },
    ),
  ),
  retryDescriptionAdvice: vi.fn(async () => {
    throw new Error('not configured')
  }),
  returnToAutomatic: vi.fn(async () => undefined),
  getPolicyState: vi.fn(async (): Promise<PolicyStateView> => ({
    schema_version: 'metadata-policy-notebook-v2',
    policy_id: 'policy-1',
    profile: {
      name: 'Default',
      options: {},
      destinations: {},
    },
    rich_qualification: [],
    audiobook_qualification: inertAudiobookQualification,
  })),
  getPreviewPosture: vi.fn(async (): Promise<PreviewPostureView> => ({
    schema_version: 'preview-posture-v1',
    posture: 'review',
    authority: 'none',
    can_leave_preview: false,
  })),
  getAutomaticSafety: vi.fn(async () => ({
    paused: false,
    global_suspension: null,
    category_suspensions: {},
  })),
  getPreviewSample: vi.fn(async (): Promise<PreviewSampleView> => ({
    schema_version: 'preview-outcome-sample-v2',
    authority: 'none',
    items: [],
    next_cursor: null,
    none_decided: true,
  })),
  getPolicyTransition: vi.fn(async () => null),
  policyCommand: async <T,>() => ({}) as T,
  // The page previews and activates through typed client methods; this fake
  // sends both through `policyCommand`, so a test scripts every policy command
  // by its path in one place. The named checks those methods make are the
  // real client's and are tested through it. The real `policyCommand` accepts
  // neither path, so the fake reaches it through a loose test-only type.
  previewPolicy(draft) {
    return (this.policyCommand as ScriptedPolicyCommand)('preview', draft)
  },
  activatePolicy(request) {
    return (this.policyCommand as ScriptedPolicyCommand)('activate', request)
  },
  getActivity: vi.fn(async () => activity()),
  getActivityPermissionReadiness: vi.fn(async () => permissionReadiness(activity())),
  downloadActivityWritePlan: vi.fn<ReviewHttp['downloadActivityWritePlan']>(async () => ({
    blob: new Blob(['"Library"\r\n'], { type: 'text/csv;charset=utf-8' }),
    filename: 'mechanical-librarian-write-plan.csv',
  })),
  getActivityConsent: vi.fn(async () => consentOf(activity())),
  getActivityTransitions: vi.fn(async () => ({ events: [], has_more: false })),
  activityCommand: vi.fn(async () => undefined),
  retryFieldEffect: vi.fn(async () => undefined),
  logout: vi.fn(async () => undefined),
  changePassword: vi.fn(async () => undefined),
  logoutOthers: vi.fn(async () => undefined),
  recordLibraryVisit: vi.fn(async () => undefined),
})

/**
 * A stream the test drives by hand, with the shape the shipped bridge sees.
 * `announce` delivers one frame exactly as the server's would, so a test can say
 * what changed, for whom, and at which position, without a server.
 */
export const createLiveStream = (): LiveUpdateStream & {
  announce: (update: LiveUpdate) => void
  setState: (state: LiveStreamState) => void
} => {
  const listeners = new Set<(update: LiveUpdate) => void>()
  const stateListeners = new Set<(state: LiveStreamState) => void>()
  let state: LiveStreamState = 'live'
  let hasBeenLive = true
  return {
    get state() {
      return state
    },
    get hasBeenLive() {
      return hasBeenLive
    },
    subscribe: (listener) => {
      listeners.add(listener)
      return () => {
        listeners.delete(listener)
      }
    },
    observeState: (listener) => {
      stateListeners.add(listener)
      return () => stateListeners.delete(listener)
    },
    close: () => undefined,
    announce: (update) => {
      for (const listener of [...listeners]) listener(update)
    },
    setState: (next) => {
      state = next
      if (next === 'live') hasBeenLive = true
      for (const listener of [...stateListeners]) listener(state)
    },
  }
}

// Matches the element whose whole text is `text`, across the inline count
// phrases it renders (#1366); the default matcher reads one text node only.
export const wholeText = (text: string) => (_: string, element: Element | null) =>
  element?.textContent.replace(/\s+/gu, ' ') === text &&
  ![...element.children].some((child) => child.textContent.replace(/\s+/gu, ' ') === text)
/**
 * Loads the lazily imported route modules, as a file's `beforeAll`.
 *
 * Routes load on first render, as in the browser. Without this, a file's first
 * test pays their first import and transform inside its own find timeout, which
 * a runner shared with other test files can exceed (the Library search caret
 * test failed that way while the route was still loading).
 */
export const loadRouteModules = async () => {
  await Promise.all([
    import('../src/routes/LibraryWorkspace'),
    import('../src/routes/CoversView'),
    import('../src/routes/DuplicatesView'),
    import('../src/routes/NamesView'),
    import('../src/routes/GenresView'),
    import('../src/routes/DetailPage'),
    import('../src/routes/PolicyPage'),
    import('../src/routes/ActivityPage'),
    import('../src/routes/SettingsPage'),
  ])
}

// A route moves focus a frame or two after its content appears, and a key or
// a focus() before then is taken back. Let those frames run first.
export const focusSettled = () =>
  act(
    () =>
      new Promise<void>((resolve) => {
        requestAnimationFrame(() => requestAnimationFrame(() => resolve()))
      }),
  )

export const renderRoute = (entry: string, http = createHttp(), updates?: LiveUpdateStream) => {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const router = createApplicationRouter(
    http,
    queryClient,
    createMemoryHistory({ initialEntries: [entry] }),
    updates,
  )
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  )
  return { http, queryClient, router }
}

export const openActivityAuthority = async (user: ReturnType<typeof userEvent.setup>) => {
  await user.click(await screen.findByText('Write controls'))
}

/** One synthetic outstanding question, shared by queue and navigation proof. */
export const attentionItem = (overrides: Partial<AttentionItemView> = {}): AttentionItemView => ({
  id: 'case-1',
  destination: 'title',
  title: 'A Book',
  authors: [],
  library: 'Books',
  mediaKind: 'epub',
  classificationReason: 'Title needs a decision',
  notices: [],
  provenance: [],
  workAttentionCount: 1,
  ...overrides,
})
