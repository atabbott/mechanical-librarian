export type ReadWorkClass = 'foreground' | 'background'

import type { components, paths } from '../generated/review-api'
import type { components as responseComponents } from '../generated/review-api-response'
import type { D, OperationKey } from '../generated/review-decoders'
import { DecodeFailure, matchOperation, responseDecoders } from '../generated/review-decoders'
import settingsVocabulary from '../../../src/mechanical_librarian/interfaces/web/settings_vocabulary.json'

// Request bodies keep the document's own types; a decoded response has the
// response-truth type, where every property but the pinned omissions is
// required (ADR-0091 decision 2).
type Schema<Name extends keyof components['schemas']> = components['schemas'][Name]
type ResponseSchema<Name extends keyof responseComponents['schemas']> =
  responseComponents['schemas'][Name]
// Holds a literal tuple to exactly the members of a generated enum: an extra
// member fails the element type, and a missing one fails the parameter type,
// which names the missing members (#1576).
export const lits =
  <T extends string>() =>
  <const V extends readonly T[]>(
    values: V &
      ([Exclude<T, V[number]>] extends [never]
        ? unknown
        : { missing_members: Exclude<T, V[number]> }),
  ) =>
    values
type LibraryDto = ResponseSchema<'_LibraryResponse'>
type LibraryCountsDto = ResponseSchema<'_ReviewCounts'>
type LibraryProgressDto = ResponseSchema<'_LibraryProgressResponse'>
type LibraryCoverDto = ResponseSchema<'_LibraryCover'>
type ReportDetailDto = ResponseSchema<'_ReportDetailResponse'>
type AttentionDto = ResponseSchema<'_AttentionResponse'>
// The Covers view reads its page as decoded: every member is already the
// closed shape a tab renders, so nothing is renamed (#1633).
export type CoversView = ResponseSchema<'_CoversResponse'>
// Duplicates (#1342): one group per work held more than once.
export type DuplicatesView = ResponseSchema<'_DuplicatesResponse'>
export type DuplicatesMatch = DuplicatesView['match']
export type DuplicateGroup = DuplicatesView['groups'][number]
export type DuplicateMember = DuplicateGroup['members'][number]
export type DuplicateTier = DuplicateGroup['tier']
// Names (#1522): each library's names held under several forms, one role's
// groups, and one form's works. A form is named in a request by its token only.
export type NameVariantsView = ResponseSchema<'_NameVariantsResponse'>
export type NameVariantsLibrary = NameVariantsView['libraries'][number]
export type NameGroupsView = ResponseSchema<'_NameGroupsResponse'>
export type NameGroup = NameGroupsView['groups'][number]
export type NameFold = NameGroup['folds'][number]
export type NameRole = NameGroupsView['role']
export type NameWorksView = ResponseSchema<'_NameWorksResponse'>
export type NameWork = NameWorksView['works'][number]
// Genres (#1347): one library's genre list, its unknown names a page at a
// time, a search over it, the works holding one name, and one change to it. A
// listed name travels only as its token.
export type GenreListView = ResponseSchema<'_GenreListResponse'>
export type GenreRow = GenreListView['genres'][number]
export type GenreName = GenreListView['names'][number]
export type GenreMeaning = GenreName['meaning']
export type GenreReason = ResponseSchema<'_GenreMeaningLeftOut'>['reason']
export type GenreUnknownName = GenreListView['unknown']['names'][number]
export type GenreUnknownView = ResponseSchema<'_GenreUnknownResponse'>
export type GenreSearchView = ResponseSchema<'_GenreSearchResponse'>
export type GenreWorksView = ResponseSchema<'_GenreWorksResponse'>
export type GenreWork = GenreWorksView['works'][number]
// What a press of Apply reaches, and the newest press of the same answer (#1347).
export type GenreApplyOffer = ResponseSchema<'_GenreApplyOffer'>
export type GenreApplyStatus = ResponseSchema<'_GenreApplyStatus'>
export type GenreApplyWork = ResponseSchema<'_GenreApplyWork'>
export type GenreApplyRequest = Schema<'_GenreApplyRequest'>
export type GenreApplyResult = ResponseSchema<'_GenreApplyResponse'>
export type GenreChange = Schema<'_GenreListChangeRequest'>
export type GenreChangeResult = ResponseSchema<'_GenreListChangeResponse'>
// File health (#1343): the works with a finding about their files.
type FileHealthDto = ResponseSchema<'_FileHealthResponse'>
export type FileHealthKind = FileHealthDto['counts'][number]['kind']
export interface FileHealthWork {
  /** The work's connection, library and item, as one list key. */
  key: string
  address: WorkAddress
  title: string
  authors: readonly string[]
  libraryName: string
  /** The Works search that opens the work; null when Library has no row for it. */
  link: FileHealthDto['items'][number]['link']
  mediaHealth: readonly MediaHealthObservationView[]
  /** The prepared ebook's header declares encryption. */
  ebookEncrypted: boolean
  preparation: FileHealthDto['items'][number]['preparation']
  excluded: FileHealthDto['items'][number]['excluded']
}
export interface FileHealthView {
  counts: FileHealthDto['counts']
  /** Every listed work, and those of the chosen kind. */
  works: number
  total: number
  items: readonly FileHealthWork[]
}
// Files on disk (#1344): each mount's book files beside Audiobookshelf's lists.
export type FileCensusView = ResponseSchema<'_FileCensusResponse'>
export type CoverWorkView = CoversView['items'][number]
export type CoverTab = CoversView['view']
// Taste profile is a Covers tab with no page of books (#1372). Picks is the
// calibration screen, reached only from Start; it is never a shown tab.
export type CoversTab = CoverTab | 'taste' | 'picks'
// The works calibration offers now, in the order to pick (#1372 PR 3).
export type CoverCalibrationView = ResponseSchema<'_CoverCalibrationResponse'>
export type TasteProfileView = ResponseSchema<'_TasteProfileResponse'>
// What Automatic would switch by taste, from what has been checked so far
// under the version in use (#1372 PR 5, K7).
export type TastePreviewView = ResponseSchema<'_TastePreviewResponse'>
export type TasteProtection = 'protected' | 'unprotected'
// The two taste tasks Settings configures: the profile and the suggestions.
export type TasteTask = 'cover_taste_build' | 'cover_taste_judge'
export type CoverTasteSuggestion = ResponseSchema<'_CoverTasteSuggestion'>
export type TasteBuildFailure = NonNullable<NonNullable<TasteProfileView['build']>['failure']>
export type TasteSection = ResponseSchema<'_TasteRule'>['section']
type TasteRuleRequest =
  Schema<'_TasteRuleEdit'> | Schema<'_TasteRuleAdd'> | Schema<'_TasteRuleRemove'>
// One owner edit of the version the editor opened on (#1372 PR 2 S12).
export type TasteRuleEdit = TasteRuleRequest extends infer R
  ? R extends TasteRuleRequest
    ? Omit<R, 'version'>
    : never
  : never
type CaseDetailDto = ResponseSchema<'_CaseDetailResponse'>
type ReviewFieldDto = ResponseSchema<'_ReviewField'>
type DescriptionCandidateDto = ResponseSchema<'DescriptionAdviceCandidate'>
type DescriptionBindingDto = ResponseSchema<'DescriptionAdviceBinding'>
type OwnerControlDto = ResponseSchema<'_OwnerControl'>
type EvidenceDto = ResponseSchema<'_EvidenceResponse'>
type HistoryDto = ResponseSchema<'_HistoryResponse'>
type ChoiceContextDto = ResponseSchema<'_ChoiceContext'> &
  Partial<Pick<ResponseSchema<'_FieldChoiceContext'>, 'match_basis'>>
type CoverObservationDto = ResponseSchema<'_CoverObservation'>
type CoverConsiderationDto = ResponseSchema<'_CoverConsiderationResponse'>
type ProviderOutcomeDto = ResponseSchema<'_ProviderOutcome'>
type MediaHealthDto = ResponseSchema<'_MediaHealthObservation'>
type RecordingIdentityBasisDto = ResponseSchema<'_RecordingIdentityBasis'>
type RecordingAdmissionBasisDto = ResponseSchema<'_RecordingAdmissionBasis'>
type RecordingMatchBasisDto = ResponseSchema<'_RecordingMatchBasis'>
type DecisionAcknowledgementDto =
  | ResponseSchema<'_DecisionAcknowledgement'>
  | ResponseSchema<'_DescriptionSelectionAcknowledgement'>
export type SettingsView = ResponseSchema<'SettingsView'>
export type SettingsWrite = Schema<'_SettingsWriteRequest'>
export type PasswordChange = Schema<'_PasswordChangeRequest'>
export type AppearanceView = ResponseSchema<'_AppearanceResponse'>
// The closed OpenRouter failures an owner may see, each with its own remedy.
const reviewerFailureCodes = [
  'invalid_key',
  'quota_exhausted',
  'rate_limited',
  'model_unavailable',
  'model_text_only',
  'malformed_response',
  'unreachable',
  'response_too_large',
  'timed_out',
  'data_policy_refused',
  'image_limit_exceeded',
  'spend_limit_reached',
  'request_refused',
] as const
export type ReviewerFailureCode = (typeof reviewerFailureCodes)[number]
// A cover comparison may also be refused unsent at its daily limit (#2773),
// or at the monthly limit (ADR-0120).
export type CoverReviewerFailureCode =
  ReviewerFailureCode | 'daily_limit' | 'spending_limit' | 'spending_held' | 'unconfirmed_charges'
// The reviewer-access answers are decoded whole (#1690); these are their
// response-truth types, and the mappers below keep only the named checks.
export type ReviewerEngineStatus = ResponseSchema<'ReviewerEngineStatus'>
export type ReviewerState = ReviewerEngineStatus['state']
export type ReviewerReason = NonNullable<ReviewerEngineStatus['reason']>
export type DescriptionModelMetadata = ResponseSchema<'DescriptionModelMetadata'>
export type TestedDescriptionModel = ResponseSchema<'TestedDescriptionModel'>
export type CoverModelMetadata = ResponseSchema<'CoverModelMetadata'>
export type ReviewerTask =
  'cover_observation' | 'description_rewrite' | 'cover_taste_build' | 'cover_taste_judge'
export type ReviewerAccessView = ResponseSchema<'ReviewerAccessView'>
// Direct Anthropic and OpenAI access (ADR-0109): keys, each task's lab
// choice, the pinned family table and each task's measured family.
export type ReviewerLabAccessView = ResponseSchema<'ReviewerLabAccessView'>
export type LabEngine = 'anthropic' | 'openai'
export type ModelFamily = ReviewerLabAccessView['families'][number]['family']
// The month's reviewer figures and the monthly limit (ADR-0120), in
// nanodollars, the limit in whole dollars.
export type ReviewerSpendingView = ResponseSchema<'ReviewerSpendingView'>
// Sent with a model change: ask until the limit, or change without new questions.
export type SpendingAnswer = 'ask' | 'without'

// These validators live at the DTO mapping boundary so the editor cannot
// silently become stricter than the generated API contract. Their names make
// the contract directly testable and let TypeScript keep every caller on the
// same exact input shape.
export const settingsSecretValid = (value: string) =>
  value.length >= settingsVocabulary.secret.minimum &&
  value.length <= settingsVocabulary.secret.maximum &&
  new RegExp(settingsVocabulary.secret.printable_ascii, 'u').test(value) &&
  !value.toLowerCase().startsWith(settingsVocabulary.secret.forbidden_prefix)

export const settingsIntegerValid = (value: number, minimum: number, maximum?: number) =>
  Number.isInteger(value) && value >= minimum && (maximum === undefined || value <= maximum)

export const settingsTextValid = (value: string, minimum: number, maximum: number) => {
  const codePoints = Array.from(value).length
  return codePoints >= minimum && codePoints <= maximum
}

export const settingsEndpointValid = (value: string) =>
  settingsTextValid(value, settingsVocabulary.endpoint.minimum, settingsVocabulary.endpoint.maximum)

const endpointShape = new RegExp(settingsVocabulary.endpoint.pattern)

// Whether an address says how and where to reach a library (#2576). Save asks
// it too and decides: this refuses nothing that Save accepts.
export const settingsEndpointNamesHost = (value: string) => {
  const parts = endpointShape.exec(value)
  if (parts === null) return false
  const port = parts[1]
  return !port || (Number(port) > 0 && Number(port) <= settingsVocabulary.endpoint.maximum_port)
}

const browserAddressShape = new RegExp(settingsVocabulary.browser_address.pattern)

// Whether a work's page can be linked below this address, as Save decides.
export const settingsBrowserAddressValid = (value: string) =>
  settingsEndpointValid(value) &&
  settingsEndpointNamesHost(value) &&
  browserAddressShape.test(value)

const openLibraryEmail = new RegExp(settingsVocabulary.open_library_email.pattern)

export const settingsOpenLibraryEmailValid = (value: string) =>
  settingsTextValid(
    value,
    settingsVocabulary.open_library_email.minimum,
    settingsVocabulary.open_library_email.maximum,
  ) && openLibraryEmail.test(value)

export const settingsLocalLibraryNameValid = (value: string) =>
  settingsTextValid(
    value,
    settingsVocabulary.local_library_name.minimum,
    settingsVocabulary.local_library_name.maximum,
  ) && new RegExp(settingsVocabulary.local_library_name.pattern, 'u').test(value)

export const settingsProviderKeyRequired = (adapter: string) =>
  settingsVocabulary.required_provider_keys.includes(adapter)

// ADR-0061 admits the audiobook providers keyless: they have no credential to
// collect, so no credential control may be offered for one.
export const settingsProviderKeyless = (adapter: string) =>
  settingsVocabulary.keyless_provider_adapters.includes(adapter)

// The order an added Audible entry starts with. It restates the settings
// contract's own default so the browser never invents one; a unit test holds
// this list to the report vocabulary the contract is built from.
export const settingsAudibleMarketplaceOrder: readonly string[] =
  settingsVocabulary.audible_marketplace_order

export const settingsValidationCopy = settingsVocabulary.errors

// The lens a work belongs to; All lists every one of them (#1407). A work with
// nothing open whose latest preparation failed has its own (#1413).
export const attentionStates = [
  'needs_attention',
  'no_attention_needed',
  'not_matched',
  'preparation_failed',
] as const
lits<Schema<'_LibraryWork'>['attention_state']>()(attentionStates)
export type AttentionState = (typeof attentionStates)[number]
// Looks wrong and New cut across the four lenses above (#1334, #1351).
export type LibraryLens = 'all' | AttentionState | 'flagged' | 'new'
// The closed rule list a Library row's findings name, in its order (#1334).
export const valueFlagRules = [
  'title_part_number',
  'title_disc_number',
  'title_is_author',
  'title_has_author',
  'title_all_capitals',
  'title_all_lower_case',
  'title_announcement',
  'credit_label',
] as const
lits<Schema<'_LibraryValueFlag'>['rule']>()(valueFlagRules)
export type ValueFlagRule = (typeof valueFlagRules)[number]
export type TitleFlagRule = Exclude<ValueFlagRule, 'credit_label'>
// Only a contributor list carries a credit label; every other rule reads the
// title. The schema cannot state the pairing, so `mapLibrary` checks it.
export type ValueFlagView =
  | { destination: 'title'; rule: TitleFlagRule }
  | { destination: 'authors' | 'narrators'; rule: 'credit_label' }
// Why a work with no case reads as it does: nothing to decide, a preparation
// that could not finish, or the reason no provider matched it (#1407).
export const workSummaryStates = [
  'no_decision_recorded',
  'preparation_failed',
  'not_matched_refused',
  'not_matched_unavailable_scheduled',
  'not_matched_unavailable',
  'not_matched_adapter_fault',
  'not_matched_no_match',
] as const
lits<Schema<'_LibraryWorkSummary'>['state']>()(workSummaryStates)
export type WorkSummaryState = (typeof workSummaryStates)[number]
export type DetailSubview = 'evidence' | 'history'
export type PolicySection = 'identity' | 'publication' | 'curation' | 'unsupported'
export const DECISION_OUTCOMES = [
  'accept',
  'keep_current',
  'reject',
  'owner_entered',
  'withdraw',
  'pin',
  'unpin',
] as const
lits<Schema<'_HistoryDecisionItem'>['outcome']>()(DECISION_OUTCOMES)
export type DecisionOutcome = (typeof DECISION_OUTCOMES)[number]
export type DecisionAction = Extract<DecisionOutcome, 'accept' | 'keep_current'>

export interface LibrarySearch {
  lens: LibraryLens
  /** Library's Covers (#1633), Duplicates (#1342), Names (#1522), Genres (#1347) or File health (#1343) view; absent is Works. */
  view?: 'covers' | 'duplicates' | 'names' | 'genres' | 'file_health'
  /** File health: the chosen kind of finding; absent is every kind. */
  kind?: FileHealthKind
  /** Duplicates: the open group's key; Names: the open group's token. */
  group?: string
  match?: DuplicatesMatch
  /** Duplicates and File health: the list page after the first; Works and Covers page by `cursor`.
   * Names pages by `cursor` and shows `page` beside it. */
  page?: number
  /** Names: narrators when not authors, the library's name when there are
   * several, and the chosen form's token. Never a name's text. Genres keeps
   * the library's name too. */
  role?: 'narrators'
  library?: string
  form?: string
  /** Genres: the open row, `name:<token>`, `genre:<id>`, `left:<reason>` or `new`. */
  open?: string
  /** The Covers tab, and the book whose covers are open in it. */
  tab?: CoversTab
  cover?: string
  /**
   * Switched's Show: `taste-<n>` or a measured rule's reason (#2383). The
   * route names it undefined where it does not apply, so a raw value in the
   * address cannot survive the router's merge.
   */
  show?: string | undefined
  q?: string
  cursor?: string
  attentionCursor?: string
  preview?: string
  work?: string
  field?: string
  attention?: 'open'
  attentionLibrary?: string
  attentionField?: string
  attentionReason?: string
  attentionDetail?: 'open'
  preparation?: string
}
export interface AttentionSearch {
  q?: string
  cursor?: string
}
export interface DetailSearch {
  q?: string
  cursor?: string
  attentionCursor?: string
  attention?: 'open'
  attentionLibrary?: string
  attentionField?: string
  attentionReason?: string
  attentionDetail?: 'open'
  preparation?: string
  field?: string
  lens: LibraryLens
  subview: DetailSubview
}
export interface PolicySearch {
  section: PolicySection
}

export interface ProviderOutcomeView {
  // The companion EPUB's ISBN lane (#1723).
  companionIsbn: boolean
  // iTunes asked for an audiobook's cover alone, so it neither matches nor
  // limits the work (#1779).
  coverOnly: boolean
  providerRequests: number
  laneKind: ProviderQueryKind
  /** A title and author lane searched with the linked record's own title and authors (#1477). */
  anchored: boolean
  provider: string
  reason: string
  status: ProviderStatus
}
// Every statement this build can make about an item's media. The set is
// closed on the wire too, so a view switches on it exhaustively and a value
// outside it is a server this client does not understand rather than a row it
// renders blank; `_MediaHealthObservation` in the FastAPI adapter carries the
// same seventeen values.
export const MEDIA_HEALTH_KINDS = [
  'runtime_short_of_provider',
  'runtime_short_of_every_edition',
  'runtime_longer_than_every_edition',
  'chapter_structure_mismatch',
  'chapters_absent',
  'chapter_titles_positional',
  'track_sequence_gap',
  'track_sequence_disorder',
  'track_duration_unavailable',
  'chapter_atoms_partial',
  'tag_disagrees_across_tracks',
  'asin_disagrees_across_tracks',
  'container_unexpected',
  'codec_unexpected',
  'duration_unstated',
  'stream_encrypted',
  'media_unreadable',
] as const
lits<Schema<'_MediaHealthObservation'>['kind']>()(MEDIA_HEALTH_KINDS)
export type MediaHealthKind = (typeof MEDIA_HEALTH_KINDS)[number]
// The closed code sets an owner surface names. Each tuple restates its
// producer's StrEnum or literal set, is checked where its mapper reads it, and
// keys a label map that `satisfies` a Record over it, so a code the server can
// send and the browser cannot name fails the type check rather than reaching
// the owner as a raw code (#1286).
export const TARGET_DESTINATIONS = [
  'title',
  'subtitle',
  'authors',
  'narrators',
  'series',
  'genres',
  'publishedYear',
  'publishedDate',
  'publisher',
  'description',
  'isbn',
  'asin',
  'language',
  'explicit',
  'tags',
  'cover',
] as const
export type TargetDestination = (typeof TARGET_DESTINATIONS)[number]
export const TARGET_FIELD_STATES = [
  'value',
  'missing',
  'null',
  'empty',
  'unloaded',
  'malformed',
  'oversized',
] as const
export type TargetFieldState = (typeof TARGET_FIELD_STATES)[number]
// A file format, or for a work whose preparation stopped before its file was
// read, `audio` (an audiobook) or `unknown`.
export const MEDIA_KINDS = [
  'epub',
  'azw3',
  'mobi',
  'm4b',
  'm4a',
  'mp3',
  'audio',
  'unknown',
] as const
export type MediaKind = (typeof MEDIA_KINDS)[number]
export const PROVIDER_QUERY_KINDS = [
  'isbn',
  'work',
  'asin',
  'discovery',
  'none',
  'link',
  'record',
] as const
export type ProviderQueryKind = (typeof PROVIDER_QUERY_KINDS)[number]
export const PROVIDER_STATUSES = [
  'disabled',
  'insufficient_input',
  'candidates',
  'no_match',
  'authentication',
  'authorization',
  'rate_limited',
  'unavailable',
  'incomplete',
  'malformed',
  'oversized',
  'candidate_limit_exceeded',
  'query_limit_exceeded',
  // Not asked: Audible or Audnexus had already matched the recording by stated runtime (#1309).
  'not_needed',
  // Not a provider status: the lane failed inside Mechanical Librarian (#1498).
  'adapter_fault',
] as const
export type ProviderStatus = (typeof PROVIDER_STATUSES)[number]
export const CLAIM_KINDS = [
  'title',
  'subtitle',
  'creator',
  'contributor',
  'series',
  'series_sequence',
  'isbn',
  'asin',
  'publication_date',
  'date_event',
  'contextual_credit',
  'publisher',
  'description',
  'language',
  'subject',
  'imprint',
  'genre',
  'tag',
  'duration',
  'performance_type',
  'adult_product',
] as const
export type ClaimKind = (typeof CLAIM_KINDS)[number]
export const CLAIM_BASES = [
  'opening_matter',
  'package_metadata',
  'target_metadata',
  'embedded_tag',
  'sidecar',
  'path',
  'prior_admission',
  'kindle_header',
] as const
export type ClaimBasis = (typeof CLAIM_BASES)[number]
export const FIELD_STATES = [
  'valid',
  'absent',
  'malformed',
  'oversized',
  'unsupported',
  'untyped',
  'inapplicable',
] as const
export type FieldState = (typeof FIELD_STATES)[number]
export const AUDIO_SURFACES = [
  'container_format',
  'container_stream',
  'mp4_ilst',
  'mp4_freeform',
  'mp4_freeform_tone',
  'id3_frame',
  'id3_user_text',
  'sidecar_libation',
  'sidecar_opf',
  'sidecar_nfo',
  'sidecar_cue',
  'path_folder',
  'path_file',
] as const
export type AudioSurface = (typeof AUDIO_SURFACES)[number]
export const PREPARATION_FAILURE_STATUSES = [
  'provider',
  'configuration',
  'authentication',
  'stale',
  'transient',
  'projection',
  'failed',
  'currentness',
  'persistence',
  'unsupported_media',
  'unreadable_media',
  'parser_refused',
  'multi_file_budget_exceeded',
  'multi_file_time_exceeded',
  'missing_required_input',
  'malformed_retained_data',
  'internal_failure',
  'item_no_media',
  'item_unreadable',
  'item_oversized',
  'unknown',
] as const
export type PreparationFailureStatus = (typeof PREPARATION_FAILURE_STATUSES)[number]
export const PREPARATION_FAILURE_STAGES = [
  'extraction',
  'provider',
  'proposal',
  'admission',
  'projection',
  'complete',
] as const
export type PreparationFailureStage = (typeof PREPARATION_FAILURE_STAGES)[number]
export const PROPOSAL_OUTCOMES = [
  'propose_change',
  'acceptable_choice',
  'unresolved_choice',
  'keep',
  'reject',
  'defer',
  'ineligible',
] as const
export type ProposalOutcome = (typeof PROPOSAL_OUTCOMES)[number]
export const AUTOMATIC_OUTCOMES = ['candidate', 'keep_current', 'ignore'] as const
lits<Schema<'_HistoryAutomaticItem'>['outcome']>()(AUTOMATIC_OUTCOMES)
export type AutomaticOutcome = (typeof AUTOMATIC_OUTCOMES)[number]
// Why writes to one destination, or a whole connection, are held.
export const SUSPENSION_REASONS = [
  'connection_unavailable',
  'insufficient_permission',
  'field_unavailable',
  'unexpected_effect_behavior',
] as const
export type SuspensionReason = (typeof SUSPENSION_REASONS)[number]
export const EFFECT_CAPABILITIES = ['allowed', 'unavailable', ...SUSPENSION_REASONS] as const
export type EffectCapability = (typeof EFFECT_CAPABILITIES)[number]
export const DESTINATION_STATES = ['allowed', 'not_ready', ...SUSPENSION_REASONS] as const
export type DestinationState = (typeof DESTINATION_STATES)[number]
export const CAPABILITY_STATES = [
  'allowed',
  'partially_allowed',
  'connection_unavailable',
  'not_ready',
] as const
export type CapabilityState = (typeof CAPABILITY_STATES)[number]
export const SCAN_STATES = [
  'idle',
  'queued',
  'discovering',
  'processing',
  'completed',
  'completed_with_failures',
] as const
export type ScanState = (typeof SCAN_STATES)[number]
export const PREVIEW_DISPOSITIONS = [
  'abstention',
  'candidate',
  'conflict',
  'ignore',
  'keep_current',
  'manual',
  'unsupported',
] as const
export type PreviewDisposition = (typeof PREVIEW_DISPOSITIONS)[number]
export const TRANSITION_OUTCOMES = [
  'admitted',
  'superseded',
  'no_case',
  'retired',
  'tombstoned',
] as const
export type TransitionOutcome = (typeof TRANSITION_OUTCOMES)[number]
export const COVER_HISTORY_OUTCOMES = [
  'automatic_prepared',
  'owner_retry_prepared',
  'superseded',
  'selected',
  'kept_incumbent',
  'no_action',
  'stale',
] as const
lits<Schema<'_HistoryCoverItem'>['kind']>()(COVER_HISTORY_OUTCOMES)
export type CoverHistoryOutcome = (typeof COVER_HISTORY_OUTCOMES)[number]
// A recorded description's lifecycle: its advice, then the guarded write.
export const DESCRIPTION_STATES = [
  'requested',
  'running',
  'succeeded',
  'failed',
  'interrupted',
  'planned',
  'claimed',
  'applying',
  'reconciling',
  'retryable',
  'verified',
  'stale',
  'superseded',
  'abandoned',
  'no_change_required',
] as const
lits<Schema<'_HistoryDescriptionItem'>['state']>()(DESCRIPTION_STATES)
export type DescriptionState = (typeof DESCRIPTION_STATES)[number]
export const COVER_SOURCE_KINDS = [
  'abs',
  'epub',
  'hardcover',
  'open_library',
  'inventaire',
  'audible_catalog',
  'itunes_search',
  // The original an automatic switch replaced, offered back to the owner (#1363).
  'retained',
] as const
export type CoverSourceKind = (typeof COVER_SOURCE_KINDS)[number]
// One typed statement about an item's media, in the closed shape both the
// report detail and the terminal row carry. `cited` names what the statement
// was read from and `bound` names the rule it says the media broke, so the
// view renders evidence rather than an adjective.
export interface MediaHealthObservationView {
  bound: string
  cited: readonly string[]
  expected: string | null
  kind: MediaHealthKind
  observed: string | null
  tracks: readonly number[]
}
// One reason Media health gives for setting aside files beside the audio, with
// the files it applies to in the report's order (#1795).
export type SidecarSetAsideView =
  ResponseSchema<'_SidecarSetAside'> | ResponseSchema<'_SidecarsDisagree'>
export interface PreparationFailureView {
  attempt: number
  // The failure is the work's Book matching check, which gave up (#1355).
  checkGivenUp: boolean
  diagnosticReference: string
  mediaHealth: readonly MediaHealthObservationView[]
  provider: string
  reason: string
  recovery: string
  recoveryAttempt: number
  stage: PreparationFailureStage
  status: PreparationFailureStatus
}
export interface WorkSummaryFieldView {
  destination: TargetDestination
  state: TargetFieldState
  value: string
  // A description's formatted copy, shown in place of its text (#1995).
  formatted?: string | null
}
export interface WorkSummaryView {
  fields: readonly WorkSummaryFieldView[]
  reason: string
  state: WorkSummaryState
}
export interface ReportEvidenceView {
  basis: ClaimBasis
  /** The words the value was read from; null when they say no more than it. */
  passage: string | null
  kind: ClaimKind
  role: string | null
  state: FieldState
  value: string
}
export interface ReportChapterView {
  endMilliseconds: number
  ordinal: number
  startMilliseconds: number
  title: string | null
}
export interface ReportProviderEvidenceView {
  candidate: string
  kind: string
  provider: string
  role: string | null
  state: string
  value: string | null
}
export interface RecordingIdentityBasisView {
  basis: 'chapter_runtime_and_structure'
  provider: string
  candidate: string
}
// How the matched recording was found when its title differs from this
// audiobook's (#1723): the route, what it searched with, and the product.
export interface RecordingAdmissionBasisView {
  basis: 'companion_isbn_work' | 'companion_work' | 'companion_title' | 'path_leaf' | 'title_tag'
  searched: {
    title: string | null
    authors: readonly string[] | null
    isbn: string | null
  }
  provider: string
  candidate: string
}
// Why the sources admitted the recording (#1300): its source's running time
// beside the file's, the band they agree within, and the title rule that
// matched, with the series name a band rung removed.
export interface RecordingMatchBasisView {
  provider: string
  candidate: string
  source: string
  fileSeconds: number
  providerSeconds: number
  bandSeconds: number
  wholeMinutes: boolean
  titleMatch: RecordingMatchBasisDto['title_match']
  seriesName: string | null
  /** The rung removed the series' number with its name. */
  seriesNumbered: boolean
  /** The case's own Series already names it. */
  seriesKept: boolean
}
export interface ReportDetailView {
  recordingIdentityBasis: RecordingIdentityBasisView | null
  recordingAdmissionBasis: RecordingAdmissionBasisView | null
  audiobookReviewScope: 'work' | 'recording' | null
  chapters: readonly ReportChapterView[]
  chaptersTruncated: boolean
  coverPresent: boolean
  coverSurface: AudioSurface | null
  evidence: readonly ReportEvidenceView[]
  evidenceTruncated: boolean
  /** The work's Audiobookshelf connection, which addresses its book link (#1477). */
  connection: string
  item: string
  library: string
  libraryDisplayName?: string
  mediaHealth: readonly MediaHealthObservationView[]
  sidecarsSetAside: readonly SidecarSetAsideView[]
  mediaKind: MediaKind
  providerSources: readonly ProviderOutcomeView[]
  providerEvidence: readonly ReportProviderEvidenceView[]
  providerEvidenceTruncated: boolean
  reportId: string
  title: string
}
// The cover the library holds for a work, retained by its current report and
// served only at the address the server names for it (#1290).
export interface LibraryCoverView {
  previewSha256: string
  width: number
  height: number
  url: string
}
export interface LibraryWorkView {
  id: string
  reviewCaseId?: string
  workId: string
  title: string
  authors: readonly string[]
  library: string
  libraryDisplayName?: string
  mediaKind: MediaKind
  attentionCount: number
  // The fields an owner pin holds on this work (ADR-0085, Amendment 2).
  pinnedCount: number
  attention: AttentionState
  // Where this work opens, and what opens there. A work with a review case
  // points at that case; a work with only a published report points at the
  // report itself, which is the one route its evidence has; a work that
  // produced neither has nothing to open. The server names which, because
  // reading it back off the URL's shape would break on a route rename.
  detailUrl: string | null
  detailKind: 'case' | 'report' | null
  preparation: PreparationFailureView | null
  preparationOutcomes: readonly ProviderOutcomeView[]
  summary: WorkSummaryView | null
  cover?: LibraryCoverView
  /** What looks wrong with the current values, one finding per rule (#1334). */
  valueFlags: readonly ValueFlagView[]
  /**
   * Whether the header offers Find this book, by the link view's own rule, so
   * the header shows its final entry with the row (#1477).
   */
  findOffered: boolean
  /** The work's book link state and source, or null when it has none (#1477). */
  link: LibraryLinkView | null
}
export interface LibraryLinkView {
  state: OwnerLinkState
  /** `file` for a link from an identifiers file, which names no source (#1478). */
  source: 'search' | 'file'
  provider: OwnerLinkProvider | null
}
export interface LibraryCounts {
  attention: number
  all: number
  clear: number
  notMatched: number
  failed: number
  flagged: number
  /** Works first listed since the owner's last visit (#1351). */
  new: number
}
/** How far Library's listing had got when the server answered (#1351). */
export type LibraryListing = Schema<'_LibraryListing'>
export interface LibraryView {
  lens: LibraryLens
  listing: LibraryListing
  query?: string
  nextCursor?: string
  previousCursor?: string
  page: number
  counts: LibraryCounts
  works: readonly LibraryWorkView[]
}
// Library's counts in total and per library, and the works whose field
// Attention lists, per field (#1335). Computed by the server on each read.
export interface LibraryProgressView {
  totals: LibraryCounts
  libraries: readonly {
    connection: string
    library: string
    libraryDisplayName: string
    counts: LibraryCounts
  }[]
  fields: readonly { destination: TargetDestination; needYou: number }[]
}
// Why the record's earlier answer is asked again, and that answer (#2039).
export type AskedAgainView = ResponseSchema<'_AskedAgain'>
export interface AttentionItemView {
  id: string
  destination: TargetDestination
  title: string
  authors: readonly string[]
  library: string
  libraryDisplayName?: string
  mediaKind: MediaKind
  classificationReason?: string
  askedAgain?: AskedAgainView | null
  notices: readonly string[]
  provenance: readonly string[]
  workAttentionCount: number
}
export interface AttentionView {
  query?: string
  nextCursor?: string
  total: number
  items: readonly AttentionItemView[]
}
export type EvidenceRole = 'external_corroboration' | 'external_observation' | 'local_presence'

/** The words in the owner's file a value was read from, and where they stand. */
export interface EvidencePassageView {
  basis: ClaimBasis
  text: string
}
export interface ChoiceEvidenceView {
  // The language value the observation states, else null (#1802).
  language: string | null
  observation: string
  /** Null or absent when the words say no more than the value. */
  passage?: EvidencePassageView | null
  role: EvidenceRole
  source: string
}
export interface ChoiceContextView {
  alternativeId: string | null
  evidence: readonly ChoiceEvidenceView[]
  limitations: readonly string[]
  rationale: string
  recommendation: 'no_recommendation' | 'recommended'
  recommendationReason: string
  selection: 'current' | 'proposed'
  // A value offered because its source record has the book's title and
  // author, though not a confirmed match (#1355); null for any other.
  matchBasis?: 'title_and_author' | null
}
export type DescriptionAdviceView = ResponseSchema<'_DescriptionAdviceResponse'>
// The branch that chose a field's sentence; Library decides rows from it (#1791).
export type FieldCause = ReviewFieldDto['classification_cause']
// The comparison condition a withheld reason already states (#1802).
export type AutomaticWithheldCondition = ReviewFieldDto['automatic_withheld_condition']
export interface ReviewFieldView {
  classification: string
  classificationCause: FieldCause
  classificationReason: string
  destination: TargetDestination
  decisionActions: readonly DecisionAction[]
  editable: boolean
  disposition: ProposalOutcome
  effectCapability: EffectCapability
  needsAttention: boolean
  navigationRole: string
  manualHold: boolean
  // A return to automatic handling was requested; the hold stays until the
  // requested checks finish (#1755).
  manualReturnRequested: boolean
  // The requested checks finished with failures; the hold stays and nothing
  // retries them, so the owner can request them again.
  manualReturnFailed: boolean
  // The record's open Resume for the field failed, whether or not the field
  // offers Resume; outside the offer only a status line says so (C2b-21).
  resumeFailed: boolean
  // Why the record's earlier answer is asked again here, on a field asked
  // for that reason (#2039).
  askedAgain: AskedAgainView | null
  currentValue: string
  currentRaw: unknown
  // A description's formatted copy, which its card shows in place of the
  // visible text (#1995); names and sentences keep the visible text.
  currentFormatted?: string | null
  // The note beside a current ISBN or ASIN that is not a valid one (#2429).
  currentNote?: string | null
  proposedValues: readonly ResponseSchema<'_ProposedValue'>[]
  // Each proposed value's formatted copy, beside it (#1995).
  proposedFormatted?: readonly (string | null)[]
  choiceContexts: readonly ChoiceContextView[]
  proposalId: string
  targetFingerprint: string
  // The digest of what this field offers now; a choice sends it back so the
  // server refuses one made against an offer that has since changed (#1355).
  offerDigest: string
  humanDecision: ResponseSchema<'_DecisionProjection'> | null
  inventoryRole?: 'primary' | 'contextual'
  automaticDecision:
    | ResponseSchema<'_AutomaticDecisionProjection'>
    | ResponseSchema<'_CoverAutomaticDecisionProjection'>
    | null
  automaticWithheldReason: string | null
  automaticWithheldCondition: AutomaticWithheldCondition
  // In Preview, the value Automatic chose before the owner entered Preview
  // mode on a field that now reads No change (#1575).
  earlierAutomaticValue?: ResponseSchema<'_ProposedValue'> | null
  automaticSelectionSources?: readonly string[]
  notices: readonly string[]
  provenance: readonly string[]
  preservationOnly: boolean
  corroborationSources: readonly string[]
  descriptionAdvice?: DescriptionAdviceView | null
  ownerControl?: OwnerControlView | null
  // This case's own write set the field, so what the case read before it is
  // no longer the library's value (#1523).
  writtenByCase?: boolean
  // The owner's accept holds the value the case's latest write already put
  // there, so it has nothing to write (ADR-0105).
  noChangeRequired?: boolean
  // The value the case read is a description stored with formatting that a
  // restore from here would lose, so there is no way back to it (#1424).
  restoreUnavailable?: boolean
  // A refused pin waits only for the next scan to read the written value
  // back: the field's change is written (#1984).
  changeWritten?: boolean
  // An owner pin on the field with the value it keeps: in force, waiting for
  // the chosen value to be read back, or changed. And whether a pin or an
  // unpin is accepted now (ADR-0085, Amendment 2): a pin is available, or
  // waits for a change to the field to be written (J2).
  pin: {
    state: 'in_force' | 'waiting' | 'changed'
    value: ResponseSchema<'_TargetField'>
  } | null
  pinControl: { pin: 'available' | 'change_waiting' | null; unpin: boolean } | null
  currentCoverSelectionId?: string | null
  currentCoverSelectionArtifactId?: string | null
  coverConsideration?: CoverConsiderationView | null
  // The taste judge's pending suggestion and the rules it cited (#1372 PR 4b).
  coverTasteSuggestion?: CoverTasteSuggestion | null
}
// F59's owner controls (ADR-0085): each part is what the store would accept now.
export interface OwnerControlView {
  entry: { maxCharacters: number; suggestions: readonly { rule: string; value: string }[] } | null
  subset: {
    maxItems: number
    options: readonly { value: string; current: boolean; proposed: boolean; previous: boolean }[]
  } | null
  // Names entry, one per line: authors, and narrators on an audiobook (#1523).
  names: { maxItems: number; maxCharacters: number; previous: readonly string[] | null } | null
  // Series entry, each a name and an optional number (#2110).
  series: {
    maxItems: number
    maxCharacters: number
    maxNumberBytes: number
    offered: readonly ResponseSchema<'_SeriesValue'>[]
    previous: readonly ResponseSchema<'_SeriesValue'>[] | null
    pinned: readonly ResponseSchema<'_SeriesValue'>[] | null
  } | null
  // An emptied field records a clear here (#1523).
  clear: boolean
  // What owner entry compares with: on the case that wrote the field, the
  // written value (#1523).
  current: string | readonly string[] | readonly ResponseSchema<'_SeriesValue'>[] | null
  withdraw: 'available' | 'in_progress' | 'written' | null
}
export interface CoverObservationView {
  candidateReference: string
  composition: 'dense' | 'minimal' | 'unknown'
  coverTextLanguage: 'english' | 'non_english' | 'multiple' | 'no_visible_title' | 'unknown'
  explicitImagery: 'absent' | 'suggestive' | 'explicit' | 'unknown'
  formatBranding: 'absent' | 'text_edition' | 'audiobook' | 'unknown'
  medium: 'illustrated' | 'mixed' | 'photographic' | 'typographic' | 'unknown'
  overlayMarking: 'absent' | 'present' | 'unknown'
  placeholder: 'absent' | 'present' | 'unknown'
  previewSha256: string
  previewVariant: string
  promotionalText: 'absent' | 'present' | 'unknown'
  reproduction: 'clean' | 'degraded' | 'unknown'
  seriesStyling: 'standalone' | 'series_branded' | 'omnibus_or_set' | 'unknown'
  thumbnailLegibility: 'legible' | 'illegible' | 'unknown'
  tieInBranding: 'absent' | 'present' | 'unknown'
}
export interface CoverCandidateView {
  artifactId: string
  /**
   * `retained` is the original an automatic switch replaced: Put back (#1363).
   * `larger_copy` is a larger original of the current cover's own picture.
   */
  candidateKind: 'candidate' | 'larger_copy' | 'retained'
  /** Why a proposed cover cannot be chosen: a source says it belongs to a different book or edition, or names a different author or contributor (#1790). */
  contradiction?: 'book' | 'edition' | 'creator'
  deterministicCitations: readonly string[]
  deterministicRank: number | null
  deterministicRankKey: readonly (number | string)[] | null
  /** Null, with `previewSha256` and `width`, only for a retained original the decoder refused (#1362). */
  height: number | null
  identity: Readonly<Record<string, unknown>> | null
  incumbent: boolean
  matchState: 'same_edition' | 'same_book' | 'match_not_confirmed'
  /**
   * A proposed cover from the matched book; the recording stays unconfirmed
   * (#1642). `title_and_author`: from a record Book matching counts as the same
   * book by title and author; the match stays unconfirmed (#1355).
   */
  matchReason?: 'matched_book' | 'title_and_author'
  observation: CoverObservationView | null
  originalSha256: string
  ordinal: number
  previewSha256: string | null
  reference: string
  selectable: boolean
  manualEligible: boolean
  sourceKinds: readonly CoverSourceKind[]
  state: 'acceptable' | 'available' | 'excluded' | 'recommended'
  width: number | null
}
export interface CoverConsiderationView {
  choiceContexts: readonly ChoiceContextView[]
  id: string
  current: boolean
  candidates: readonly CoverCandidateView[]
  incumbent: {
    readonly reference: string | null
    readonly state: 'absent' | 'available' | 'unavailable'
  }
  omissions: readonly Readonly<Record<string, unknown>>[]
  policy: Readonly<Record<string, unknown>> | null
  /** The measured cover rules' stage from the policy report (#1363). */
  stage?: Pick<ResponseSchema<'_CoverStage'>, 'language' | 'outcome' | 'reason'> | null
  providerFetching: boolean
  ready: boolean
  policyPreferences: {
    readonly avoidPromotionalText: boolean
    readonly avoidTieInBranding: boolean
    readonly preferMinimalComposition: boolean
  }
  policyReference: string
  reviewerEngine: 'codex' | 'anthropic' | 'openai' | 'openrouter' | null
  reviewerModel: string | null
  reviewerAccessRevision: number | null
  reviewerStatus: string
  reviewerUnavailableReason:
    | 'profile contract requires memory_bytes=1073741824'
    | 'profile contract requires process_limit=32'
    | null
  reviewerFailureCode?: CoverReviewerFailureCode
  supersedesId?: string
  targetFingerprint: string
}
export interface CaseDetailView {
  recordingIdentityBasis: RecordingIdentityBasisView | null
  recordingAdmissionBasis: RecordingAdmissionBasisView | null
  /** Why the sources admitted the recording (#1300); absent on older fixtures. */
  recordingMatchBasis?: RecordingMatchBasisView | null
  audiobookReviewScope: 'work' | 'recording' | null
  id: string
  current: boolean
  target: {
    connection: string
    library: string
    libraryDisplayName?: string
    item: string
    mediaKind: MediaKind
    title: string
  }
  title: string
  authors: readonly string[]
  comparisonNotices: readonly string[]
  mediaHealth: readonly MediaHealthObservationView[]
  sidecarsSetAside: readonly SidecarSetAsideView[]
  writesConsented: boolean
  // The work waits for its check against a changed Book matching setting:
  // its choices are refused until the check finishes (#1355).
  checking: boolean
  // That check gave up: saving Book matching again, or a restart in file
  // mode, retries it. Its choices stay disabled (#1355).
  checkGivenUp: boolean
  // No preparation has read the work's current book link, null once it was
  // withdrawn: its choices are refused until one has (#2219).
  linkPending: {
    link: Pick<OwnerLinkCurrent, 'identifier' | 'provider' | 'scope' | 'title'> | null
    /** The next step when the work's latest preparation could not finish. */
    recovery: string | null
  } | null
  fields: readonly ReviewFieldView[]
}
export interface EvidenceObservationView {
  destinations: readonly TargetDestination[]
  language: string | null
  observation: string
  /** Null or absent when the words say no more than the value. */
  passage?: EvidencePassageView | null
  role: EvidenceRole
  source: string
}
export interface EvidenceView {
  items: readonly EvidenceObservationView[]
  missingLineageCount: number
  nextCursor?: string
  sourceLedger: readonly ProviderOutcomeView[]
}
export interface HistoryValueView {
  kind: string
  // `null` only for an owner's clear, whose kind is `empty` (#1523).
  value:
    | string
    | boolean
    | readonly string[]
    | readonly { name: string; sequence: string | null }[]
    | null
}
export type HistoryItemView = (
  | {
      category: 'description'
      outcome: string
      state: DescriptionState
      model: string
      engine: string
      candidate: DescriptionCandidateDto | null
      // The advice as it is written: its formatted copy and visible text,
      // both null where it can't be read (#2003).
      formatted?: string | null
      visibleText?: string | null
      selected: boolean
      // Who chose the advice. Read only on a choice; null when the event
      // carries no decision.
      chosenBy: 'owner' | 'automatic' | null
    }
  | {
      category: 'owner'
      // What the recorded decision may go on to do. A decision retained from
      // before audiobook writes existed is never applied, and the owner reads
      // that here (#968).
      applicationReason: string | null
      destination: TargetDestination
      outcome: DecisionOutcome
      previousValue: HistoryValueView | null
      selectedValue: HistoryValueView | null
      // Each description value's formatted copy (#2003).
      previousFormatted?: string | null
      selectedFormatted?: string | null
      // A carried answer's root original's day: the choice it kept (#2039).
      keptFrom?: number | null
      // It was carried to a review that offered no choice on the field (#3013).
      keptUnoffered?: boolean
    }
  | {
      category: 'automatic'
      destination: TargetDestination
      outcome: AutomaticOutcome
      previousValue: HistoryValueView | null
      selectedValue: HistoryValueView | null
      previousFormatted?: string | null
      selectedFormatted?: string | null
    }
  | {
      category: 'preview'
      dispositions: readonly { count: number; outcome: PreviewDisposition }[]
    }
  | {
      // Book matching changed what this field offers, so it asks again
      // (#1355). The line itself lands with the History copy.
      category: 'matching_changed'
      destination: TargetDestination
    }
  | {
      category: 'cover'
      automaticOutcome?: 'candidate'
      candidateCount: number
      outcome: CoverHistoryOutcome
      ownerOutcome?: 'accept' | 'keep_current' | 'reject'
      ownerMatchUnconfirmed?: boolean
      /** The chosen cover came from the matched book; its recording is unconfirmed. */
      ownerMatchedBook?: boolean
      /** A proposed cover came from the matched book, so policy notes name the recording. */
      matchedBookOffered?: boolean
      policyReasons: readonly string[]
      policyStatus?: 'recommended' | 'abstained'
      reviewerStatus: 'completed' | 'failed' | 'unavailable'
      reviewerModel?: string
      supersedesAutomatic: boolean
      /** The chosen or kept cover's picture, served by its History route (#2276). */
      pictureUrl?: string
    }
  | { category: 'transition'; outcome: TransitionOutcome; reason: string }
  | {
      // A book link the owner made, changed or withdrew (#1477). A
      // withdrawal names the link it ended.
      category: 'owner_link'
      kind: OwnerLinkHistoryKind
      // A link from an identifiers file names no source and no title, only
      // its identifier (#1478).
      source: 'search' | 'file'
      withImport: boolean
      identifier: string | null
      provider: OwnerLinkProvider | null
      scope: OwnerLinkScope
      title: string | null
    }
) & { occurredAt: number | null }
export interface HistoryView {
  items: readonly HistoryItemView[]
  nextCursor?: string
}
// Find this book (#1477). The link view, a search's cards and what a choose or
// withdraw recorded are read as decoded; the mappers below add the checks the
// schema cannot state.
export type OwnerLinkView = ResponseSchema<'_OwnerLinkView'>
export type OwnerLinkCurrent = NonNullable<OwnerLinkView['link']>
export type OwnerLinkSource = OwnerLinkView['sources'][number]
export type OwnerLinkProvider = OwnerLinkSource['provider']
export type OwnerSearchLane = OwnerLinkSource['lanes'][number]
export type OwnerLinkScope = OwnerLinkCurrent['scope']
export type OwnerLinkState = OwnerLinkCurrent['state']
export type OwnerLinkReason = NonNullable<OwnerLinkCurrent['reason']>
export type OwnerSearchView = ResponseSchema<'_OwnerSearchResponse'>
export type OwnerSearchCard = OwnerSearchView['cards'][number]
export type OwnerLinkChange = ResponseSchema<'_OwnerLinkChange'>
export type OwnerLinkHistoryKind = ResponseSchema<'_HistoryOwnerLinkItem'>['kind']
export type OwnerSearchRequest = Schema<'_OwnerSearchBody'>
// Link many works from an identifiers file (#1478): the held preview, its
// status after an uncertain import, what an import recorded and its live
// state, and what Withdraw this import withdrew.
export type IdentifierPreviewView = ResponseSchema<'_IdentifierPreview'>
export type IdentifierCountKey = keyof IdentifierPreviewView['counts']
export type IdentifierWillLinkRow = IdentifierPreviewView['will_link'][number]
export type IdentifierRefusedRow = IdentifierPreviewView['refused'][number]
export type IdentifierPreviewStatusView = ResponseSchema<'_IdentifierPreviewStatus'>
export type IdentifierImportedView = ResponseSchema<'_IdentifierImported'>
export type IdentifierImportStatusView = ResponseSchema<'_IdentifierImportStatus'>
export type IdentifierImportWithdrawalView = ResponseSchema<'_IdentifierImportWithdrawal'>
/** The catalogue address a book link belongs to. Never shown on the page. */
export interface WorkAddress {
  connection: string
  library: string
  item: string
}
export type PreparationView = ResponseSchema<'_PreparationResponse'>
// The notice after an upgrade (#2039): null when no regeneration has run or
// its notice was dismissed.
export type UpgradeNoticeView = ResponseSchema<'_UpgradeNoticeResponse'>
export type UpgradeNotice = NonNullable<UpgradeNoticeView['notice']>
// The restore point an upgrade keeps (#2164): an opaque revision, or null
// when none is kept, and the second the server deletes it, or null when it
// has no day (#2187).
export type RestorePointView = ResponseSchema<'_RestorePointResponse'>
// The preparation controls `preparationAction` sends, under
// `/api/v1/review-preparation/`; each segment hole is one encoded name.
export type PreparationActionPath =
  | 'first-boot/acknowledge'
  | 'pause'
  | 'resume'
  | `${string}/check-connection`
  | `${string}/${string}/scan`
  | `${string}/${string}/retry`
export type PreparationProgress = ResponseSchema<'_PreparationProgress'>
export type ProviderThrottlingView = ResponseSchema<'_PreparationThrottling'>
export type ProviderThrottleEntry = ProviderThrottlingView['entries'][number]
// The policy family is decoded centrally (#1692): its views are the
// response-truth types. Request bodies stay on the request schema.
export type PolicyStateView = ResponseSchema<'_PolicyProfileResponse'>
export type PreviewPostureView = ResponseSchema<'_PreviewPostureResponse'>
export type AutomaticSafetyView = ResponseSchema<'_AutomaticSafetyResponse'>
export type PreviewSampleView = ResponseSchema<'_PreviewSampleResponse'>
export type PolicyTransitionView = ResponseSchema<'_PolicyTransitionResponse'>
// The answer `read` and `mutate` return is the one the operation their path
// names decodes to (#1730). `OperationOf` resolves a path in types the way
// `matchOperation` resolves it at run time: the query is dropped, and the path
// matches a documented route segment by segment, a `{parameter}` taking exactly
// one non-empty segment. A hole in a template path (`${string}`) is one
// segment, so it can only fill a parameter; `encodeURIComponent` keeps a `/`
// out of it. A path that matches no route, or more than one, names no
// operation, and its answer is `Unrouted`, which no mapper accepts.
type HttpMethod = 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE'
type DocumentedOperation = {
  [Route in keyof paths]: {
    [M in HttpMethod]: [paths[Route][Lowercase<M>]] extends [never]
      ? never
      : paths[Route][Lowercase<M>] extends { readonly responses: unknown }
        ? `${M} ${Route}`
        : never
  }[HttpMethod]
}[keyof paths]
type Segments<S extends string> = S extends `${infer Head}/${infer Tail}`
  ? [Head, ...Segments<Tail>]
  : [S]
type WithoutQuery<P extends string> = P extends `${infer Path}?${string}` ? Path : P
type SegmentsMatch<
  Path extends readonly string[],
  Route extends readonly string[],
> = Path extends readonly [infer S extends string, ...infer PathRest extends string[]]
  ? Route extends readonly [infer R extends string, ...infer RouteRest extends string[]]
    ? (
        R extends `{${string}}` ? (S extends '' ? false : true) : [S] extends [R] ? true : false
      ) extends true
      ? SegmentsMatch<PathRest, RouteRest>
      : false
    : false
  : Route extends readonly []
    ? true
    : false
type Matches<M extends string, P extends string> = {
  [K in DocumentedOperation]: K extends `${M} ${infer Route}`
    ? SegmentsMatch<Segments<WithoutQuery<P>>, Segments<Route>> extends true
      ? K
      : never
    : never
}[DocumentedOperation]
type IsUnion<T, U = T> = T extends unknown ? ([U] extends [T] ? false : true) : never
// Distributes over a union of paths; each single path names at most one operation.
export type OperationOf<M extends string, P extends string> = P extends string
  ? true extends IsUnion<Matches<M, P>>
    ? never
    : Matches<M, P>
  : never
type Decoders = typeof responseDecoders
type Decoded<K extends OperationKey> = {
  [Status in keyof Decoders[K]]: Decoders[K][Status] extends D<infer Value> ? Value : never
}[keyof Decoders[K]]
export interface Unrouted {
  readonly unrouted: never
}
// An operation with a decoder answers what the decoder returns. One with none
// documents only 204, and `request()` accepts nothing else from it (#1731), so
// its answer is `undefined`. `map` sees only the decoded part; `request()`
// returns the 204 before any `map` runs.
type DecodedAnswer<M extends string, P extends string> =
  OperationOf<M, P> extends infer K ? (K extends OperationKey ? Decoded<K> : never) : never
type NoContent<M extends string, P extends string> =
  OperationOf<M, P> extends infer K ? (K extends OperationKey ? never : undefined) : never
export type RequestAnswer<M extends string, P extends string> = [OperationOf<M, P>] extends [never]
  ? Unrouted
  : DecodedAnswer<M, P> | NoContent<M, P>
// Every path some documented route accepts, a parameter as `${string}`, with or
// without a query: `read` and `mutate` refuse any other path, and contextually
// type a template path so that `OperationOf` can resolve it.
type RoutePattern<Route extends string> = Route extends `${infer Head}{${string}}${infer Tail}`
  ? `${Head}${string}${RoutePattern<Tail>}`
  : Route
export type RoutablePath<M extends string> = DocumentedOperation extends infer K
  ? K extends `${M} ${infer Route}`
    ? RoutePattern<Route> | `${RoutePattern<Route>}?${string}`
    : never
  : never
export type PolicyDraft = Schema<'_PolicyDraftRequest'>
export type PolicyActivationRequest = Schema<'_PolicyActivationRequest'>
export type PolicyPreviewView = ResponseSchema<'_PolicyPreviewResponse'>
// The generic policy commands `policyCommand` sends. Preview and activation are
// left out: each carries checks the schema cannot state, so only
// `previewPolicy` and `activatePolicy` send them (ADR-0091 P-X1 to P-X3).
export type PolicyCommandPath =
  | 'validate'
  | 'drafts'
  | 'automatic-safety/pause'
  | 'automatic-safety/recover'
  | 'automatic-safety/suspend'
  | 'preview-mode/enter'
  | 'preview-mode/confirm-automatic'
  | `transitions/${string}/acknowledge`
  | `transitions/${string}/retry`
// Each command's body comes from its operation in the generated `paths`, and
// its answer is what that operation's decoder returns, so a path whose request
// or answer changes fails `tsc` here. Both distribute over a union of paths, so
// a caller holding any command gets the union of their bodies and answers.
type PolicyCommandRoute<P extends PolicyCommandPath> = P extends `transitions/${string}/acknowledge`
  ? '/api/v1/metadata-policy/transitions/{transition_id}/acknowledge'
  : P extends `transitions/${string}/retry`
    ? '/api/v1/metadata-policy/transitions/{transition_id}/retry'
    : `/api/v1/metadata-policy/${P}`
type JsonContent<Part> = Part extends { content: { 'application/json': infer Json } } ? Json : never
export type PolicyCommandBody<P extends PolicyCommandPath> = P extends PolicyCommandPath
  ? paths[PolicyCommandRoute<P>]['post'] extends { requestBody: infer Body }
    ? JsonContent<Body>
    : undefined
  : never
// `mutate` adds its path's 204 answer to what it returns, and spelling that out
// lets a generic `P` compile. Every policy command has a decoder, so for any
// actual path that part is `never`.
export type PolicyCommandAnswer<P extends PolicyCommandPath> =
  | RequestAnswer<'POST', `/api/v1/metadata-policy/${P}`>
  | NoContent<'POST', `/api/v1/metadata-policy/${P}`>
export type PolicyActivationView = ResponseSchema<'_PolicyActivationResponse'>
// The activity family is decoded centrally (#1691): its views are the
// response-truth types.
type ActivityDto = ResponseSchema<'_ActivityResponse'>
// The Activity commands `activityCommand` sends, under `/api/v1/`.
export type ActivityCommandPath =
  | 'activity/consent'
  | `activity/${string}/${string}/revoke`
  | 'field-effects/pause'
  | 'field-effects/resume'
export type ActivityPreparedView = ResponseSchema<'_ActivityPrepared'>
export type ActivityLibraryView = ResponseSchema<'_ActivityLibrary'>
/** `prepared`: prepared changes this destination's permission would carry, and no other. */
export type ActivityDestinationView = ResponseSchema<'_ActivityDestination'>
/**
 * Why prepared work is not moving, split into the four different next steps an
 * owner has, plus what is moving now. One "waiting safely" number could not
 * distinguish consent they can give from a retry they must wait out (#639).
 */
export type ActivityWaitingReasonsView = ResponseSchema<'_ActivityWaitingReasons'>
export type ActivityCapabilityView = ResponseSchema<'_ActivityCapability'>
/**
 * One ledger record. `change` is the exact change, compact enough for one row
 * column; `change_detail` is the same change as a whole sentence, for a reader
 * who hears the row; `change_id` is the stable grouped identity of a change
 * whose latest transition may move; `check_group` is the preparation an
 * automatic no-change check belongs to, and is never shown.
 */
export type ActivityEventView = ResponseSchema<'_ActivityEvent'>
export type ActivityEventType = ActivityEventView['event_type']
/** How a record reached the ledger, in the owner's terms rather than the event's. */
export type ActivityCategory = ActivityEventView['category']
export type ActivityEvidenceView = ResponseSchema<'_ActivityEvidence'>
/** One exact policy setting a Policy record moved, and what it moved between. */
export type ActivityPolicyChangeView = ResponseSchema<'_ActivityPolicyChange'>
export type ActivityDiagnosticView = ResponseSchema<'_ActivityDiagnostic'>
export type ActivityTransitionView = ResponseSchema<'_ActivityTransition'>
export type ActivityTransitionsView = ResponseSchema<'_ActivityTransitions'>
export interface ActivitySearch {
  q?: string
  result?: 'stopped'
  eventType: 'all' | ActivityEventType
  rangeDays: 7 | 30 | 90
  page: number
  pageSize: 25 | 50 | 100
  /** The address asked for an event filter the ledger does not have. */
  filter?: 'unrecognised'
}
export type ActivityLedgerView = ResponseSchema<'_ActivityLedger'>
export type ActivityWaitingView = ResponseSchema<'_ActivityWaiting'>
export type ActivitySuspensionView = ResponseSchema<'_ActivitySuspension'>
export type ProviderRecoveryActivityView = ResponseSchema<'_ProviderRecoveryActivity'>
export type ProviderRecoveryDispatchReason =
  ProviderRecoveryActivityView['dispatch_reasons'][number]
export type ProviderRecoveryFailureReason = ProviderRecoveryActivityView['failure_reasons'][number]
/** A configured library whose write permission no longer applies, and why (#1370). */
export type ActivityLapsedConsentView = ResponseSchema<'_ActivityLapsedConsent'>
export type ActivityDisplayView = ActivityDto

export type ActivityPermissionReadinessView = ResponseSchema<'_ActivityPermissionReadiness'>
/** Every prepared change, grouped, with a bounded set of example rows (#1336). */
export type WritePlanView = ResponseSchema<'_WritePlan'>
export type WritePlanGroupView = WritePlanView['groups'][number]
export type WritePlanRowView = WritePlanGroupView['rows'][number]
export type WritePlanFormat = 'csv' | 'json'
/** A write plan file as received: its bytes, type and the name to save it under. */
export interface WritePlanFile {
  readonly blob: Blob
  readonly filename: string
}

/**
 * The inputs Activity's consent section reads, and nothing else. Library's
 * write-ready notice reads this so it never waits for Activity history (#1236).
 */
export type ActivityConsentView = ResponseSchema<'_ActivityConsentState'>

export type ActivityView = ActivityDisplayView

export interface PolicyDraftDisplayView {
  activeName: string
  draftName: string
  changed: boolean
}

export interface PolicyFieldDefault {
  readonly destination: string
  readonly option: string
}

// Two documents describe the same policy when every field in the closed
// catalogue resolves to the same option and destination. Comparing the raw maps
// instead made an omitted key differ from the default it stands for, so a draft
// that was semantically identical to the active policy still reported a change
// and still offered validation. The catalogue is supplied by its owner rather
// than duplicated here, which is also what keeps the chapter badges and this
// comparison from ever disagreeing.
const sameResolvedPolicy = (
  left: Record<string, string>,
  right: Record<string, string>,
  defaults: Readonly<Record<string, string>>,
) =>
  Object.keys(defaults).every(
    (key) => (left[key] ?? defaults[key]) === (right[key] ?? defaults[key]),
  ) &&
  [...Object.keys(left), ...Object.keys(right)].every(
    (key) => Object.hasOwn(defaults, key) || left[key] === right[key],
  )

export interface PolicyQualificationEntry {
  readonly identity?: string
  readonly destination?: string
  readonly operation?: string
  readonly automatic_available: boolean
  readonly field: string
  readonly option: string
}

// Preserve operation identities while callers aggregate routing availability.
export const policyAutomaticQualification = (
  state: PolicyStateView,
): readonly PolicyQualificationEntry[] => [
  ...state.audiobook_qualification,
  ...state.rich_qualification,
]

export const derivePolicyDraftDisplay = (
  active: PolicyStateView,
  draft: PolicyDraft,
  fieldDefaults: Readonly<Record<string, PolicyFieldDefault>>,
): PolicyDraftDisplayView => {
  const options = Object.fromEntries(
    Object.entries(fieldDefaults).map(([key, value]) => [key, value.option]),
  )
  const destinations = Object.fromEntries(
    Object.entries(fieldDefaults).map(([key, value]) => [key, value.destination]),
  )
  return {
    activeName: active.profile.name,
    draftName: draft.name,
    changed:
      draft.name !== active.profile.name ||
      !sameResolvedPolicy(draft.options, active.profile.options, options) ||
      !sameResolvedPolicy(draft.destinations, active.profile.destinations, destinations),
  }
}

export interface DecisionCommand {
  destination: string
  outcome: DecisionOutcome
  proposalId: string
  // An owner's clear is the closed empty value (#1523).
  selectedValue?: Schema<'_ProposedValue'> | Schema<'_EmptyValue'> | null
  targetFingerprint: string
  offerDigest: string
  idempotencyKey: string
  considerationId?: string
  coverConfirmation?: { expected_selection_id: string | null; confirm_unverified_match: boolean }
  authoredDescription?: { candidateId: string; binding: Schema<'DescriptionAdviceBinding'> }
  // For a pin, the owner's decision shown when it was pressed, or null for
  // none: the store refuses a pin over any other (#3017).
  expectedDecisionId?: string | null
}

export type DecisionAcknowledgementView = (
  | Omit<ResponseSchema<'_DecisionAcknowledgement'>, 'confirmation'>
  | Omit<ResponseSchema<'_DescriptionSelectionAcknowledgement'>, 'confirmation'>
) & { confirmation: { status: 'confirmed'; case: CaseDetailView } | { status: 'unavailable' } }

export interface ReviewHttp {
  getAppearance(signal?: AbortSignal, workClass?: ReadWorkClass): Promise<AppearanceView>
  getSettings(signal?: AbortSignal, workClass?: ReadWorkClass): Promise<SettingsView>
  writeSettings(value: SettingsWrite, signal?: AbortSignal): Promise<SettingsView>
  getReviewerAccess(signal?: AbortSignal, workClass?: ReadWorkClass): Promise<ReviewerAccessView>
  refreshOpenRouter(signal?: AbortSignal, task?: ReviewerTask): Promise<ReviewerAccessView>
  configureOpenRouter(
    value: {
      expected_revision: number
      api_key: string
      model?: string
      task?: ReviewerTask
      spending?: SpendingAnswer
    },
    signal?: AbortSignal,
  ): Promise<ReviewerAccessView>
  getReviewerLabAccess(
    signal?: AbortSignal,
    workClass?: ReadWorkClass,
  ): Promise<ReviewerLabAccessView>
  getReviewerSpending(
    signal?: AbortSignal,
    workClass?: ReadWorkClass,
  ): Promise<ReviewerSpendingView>
  setMonthlyLimit(value: {
    limit: number | null
    expected_revision: number
  }): Promise<ReviewerSpendingView>
  // The owner's press: ask what waits until the monthly limit (decision 16).
  askUntilTheLimit(expectedRevision: number): Promise<ReviewerSpendingView>
  // Without a family and task only the key is checked and saved.
  configureLab(
    engine: LabEngine,
    value: {
      expected_revision: number
      api_key: string
      family?: ModelFamily
      task?: ReviewerTask
      spending?: SpendingAnswer
    },
    signal?: AbortSignal,
  ): Promise<ReviewerLabAccessView>
  clearLab(
    engine: LabEngine,
    expectedRevision: number,
    signal?: AbortSignal,
  ): Promise<ReviewerLabAccessView>
  testDescriptionModel(
    value: { expected_revision: number; api_key: string; model: string },
    signal?: AbortSignal,
  ): Promise<TestedDescriptionModel>
  testTasteModel(
    value: { expected_revision: number; api_key: string; model: string },
    signal?: AbortSignal,
    task?: TasteTask,
  ): Promise<CoverModelMetadata>
  clearOpenRouter(expectedRevision: number, signal?: AbortSignal): Promise<ReviewerAccessView>
  selectReviewer(
    engine: null,
    expectedRevision: number,
    signal?: AbortSignal,
    task?: ReviewerTask,
  ): Promise<ReviewerAccessView>
  getLibrary(
    search: LibrarySearch,
    signal?: AbortSignal,
    workClass?: ReadWorkClass,
  ): Promise<LibraryView>
  getLibraryProgress(signal?: AbortSignal, workClass?: ReadWorkClass): Promise<LibraryProgressView>
  /**
   * Records one use of Library (#1351). `listing` is what a rendered New lens
   * showed; every other use sends null, which keeps the visit going.
   */
  recordLibraryVisit(listing: LibraryListing | null, signal?: AbortSignal): Promise<void>
  getUpgradeNotice(signal?: AbortSignal, workClass?: ReadWorkClass): Promise<UpgradeNoticeView>
  dismissUpgradeNotice(regenerationId: string, signal?: AbortSignal): Promise<void>
  getRestorePoint(signal?: AbortSignal, workClass?: ReadWorkClass): Promise<RestorePointView>
  deleteRestorePoint(expectedRevision: string, signal?: AbortSignal): Promise<void>
  getReportDetail(
    detailUrl: string,
    signal?: AbortSignal,
    workClass?: ReadWorkClass,
  ): Promise<ReportDetailView>
  getAttention(
    search: AttentionSearch,
    signal?: AbortSignal,
    workClass?: ReadWorkClass,
  ): Promise<AttentionView>
  /** A Covers tab's page after `cursor`, or only the book `cover` under it. */
  getCovers(
    view: CoverTab,
    at?: { cursor?: string; cover?: string; q?: string; show?: string },
    signal?: AbortSignal,
    workClass?: ReadWorkClass,
  ): Promise<CoversView>
  /** Library → Duplicates: every work held more than once, at one match level. */
  getDuplicates(
    match: DuplicatesMatch,
    signal?: AbortSignal,
    workClass?: ReadWorkClass,
  ): Promise<DuplicatesView>
  /** Library → Names: each library's count of names held under several forms. */
  getNameVariants(signal?: AbortSignal, workClass?: ReadWorkClass): Promise<NameVariantsView>
  /** One library's groups of author or narrator forms, a page after `cursor`. */
  getNameGroups(
    at: { connection: string; library: string; role: NameRole; cursor?: string | undefined },
    signal?: AbortSignal,
    workClass?: ReadWorkClass,
  ): Promise<NameGroupsView>
  /** The works holding the form `form` names by its token, a page after `cursor`. */
  getNameWorks(
    at: {
      connection: string
      library: string
      role: NameRole
      form: string
      cursor?: string | undefined
    },
    signal?: AbortSignal,
    workClass?: ReadWorkClass,
  ): Promise<NameWorksView>
  /** Library → Genres: one library's genre list; absent `library` is the first. */
  getGenreList(
    library: string | undefined,
    signal?: AbortSignal,
    workClass?: ReadWorkClass,
  ): Promise<GenreListView>
  /** A bounded page of unknown names, or one exact unknown by its opaque token. */
  getGenreUnknown(
    at: { library: string } & ({ cursor: string } | { name: string }),
    signal?: AbortSignal,
    workClass?: ReadWorkClass,
  ): Promise<GenreUnknownView>
  /** Genres and names matching `q` in one library. */
  searchGenres(
    at: { library: string; q: string },
    signal?: AbortSignal,
    workClass?: ReadWorkClass,
  ): Promise<GenreSearchView>
  /** A page of works holding the name `name` stands for by its token. */
  getGenreWorks(
    at: { library: string; name: string; page?: number },
    signal?: AbortSignal,
    workClass?: ReadWorkClass,
  ): Promise<GenreWorksView>
  /** One change to a library's genre list, at the revision it was read at. */
  changeGenreList(
    change: GenreChange,
    idempotencyKey: string,
    signal?: AbortSignal,
  ): Promise<GenreChangeResult>
  /** Apply a name's answer to the works the works read listed, at most 200. */
  applyGenreAnswer(
    request: GenreApplyRequest,
    idempotencyKey: string,
    signal?: AbortSignal,
  ): Promise<GenreApplyResult>
  /** Try again the writes of one application that Audiobookshelf did not answer. */
  retryGenreApplication(applicationId: string, signal?: AbortSignal): Promise<GenreApplyResult>
  /** Library → File health: a page of the works of one kind, or of every kind. */
  getFileHealth(
    kind: FileHealthKind | undefined,
    page: number,
    filters?: Pick<LibrarySearch, 'q' | 'library'>,
    signal?: AbortSignal,
    workClass?: ReadWorkClass,
  ): Promise<FileHealthView>
  /** The book files on each media mount, and one page of those to check. */
  getFileCensus(
    page: number,
    signal?: AbortSignal,
    workClass?: ReadWorkClass,
  ): Promise<FileCensusView>
  /** Covers → picks: up to 25 works whose cover the owner can pick now. */
  getCoverCalibration(
    signal?: AbortSignal,
    workClass?: ReadWorkClass,
  ): Promise<CoverCalibrationView>
  /** Covers → Taste profile: the profile in use, its versions and build. */
  getTasteProfile(signal?: AbortSignal, workClass?: ReadWorkClass): Promise<TasteProfileView>
  getTastePreview(
    protection: TasteProtection,
    signal?: AbortSignal,
    workClass?: ReadWorkClass,
  ): Promise<TastePreviewView>
  /** Try again after the failed build `buildId`; it counts against the daily limit. */
  retryTasteBuild(buildId: string, signal?: AbortSignal): Promise<TasteProfileView>
  /** Try again for the works whose check against `version`, in use, failed. */
  retryTasteJudge(version: number, signal?: AbortSignal): Promise<TasteProfileView>
  /** Covers → Taste profile: save one rule edit as a new version at once. */
  editTasteRule(
    version: number,
    edit: TasteRuleEdit,
    signal?: AbortSignal,
  ): Promise<TasteProfileView>
  getCaseDetail(
    reviewCaseId: string,
    signal?: AbortSignal,
    workClass?: ReadWorkClass,
  ): Promise<CaseDetailView>
  getCaseSuccessor(
    reviewCaseId: string,
    signal?: AbortSignal,
    workClass?: ReadWorkClass,
  ): Promise<string | null>
  getEvidence(
    reviewCaseId: string,
    cursor?: string,
    signal?: AbortSignal,
    workClass?: ReadWorkClass,
  ): Promise<EvidenceView>
  getHistory(
    reviewCaseId: string,
    signal?: AbortSignal,
    workClass?: ReadWorkClass,
  ): Promise<HistoryView>
  retryCoverConsideration(
    reviewCaseId: string,
    signal?: AbortSignal,
  ): Promise<CoverConsiderationView>
  getPreparation(signal?: AbortSignal, workClass?: ReadWorkClass): Promise<PreparationView>
  preparationAction(
    path: PreparationActionPath,
    signal?: AbortSignal,
  ): Promise<PreparationView | PreparationProgress>
  dismissPreparation(runId: string, signal?: AbortSignal): Promise<PreparationView>
  retryProviderRecovery(expectedGeneration: number, signal?: AbortSignal): Promise<SettingsView>
  recordDecision(
    reviewCaseId: string,
    command: DecisionCommand,
    signal?: AbortSignal,
  ): Promise<DecisionAcknowledgementView>
  retryDescriptionAdvice(reviewCaseId: string, signal?: AbortSignal): Promise<void>
  returnToAutomatic(reviewCaseId: string, destination: string, signal?: AbortSignal): Promise<void>
  getPolicyState(signal?: AbortSignal, workClass?: ReadWorkClass): Promise<PolicyStateView>
  getPreviewPosture(signal?: AbortSignal, workClass?: ReadWorkClass): Promise<PreviewPostureView>
  getAutomaticSafety(signal?: AbortSignal, workClass?: ReadWorkClass): Promise<AutomaticSafetyView>
  getPreviewSample(signal?: AbortSignal, workClass?: ReadWorkClass): Promise<PreviewSampleView>
  getPolicyTransition(
    signal?: AbortSignal,
    workClass?: ReadWorkClass,
  ): Promise<PolicyTransitionView | null>
  previewPolicy(draft: PolicyDraft, signal?: AbortSignal): Promise<PolicyPreviewView>
  activatePolicy(
    request: PolicyActivationRequest,
    signal?: AbortSignal,
  ): Promise<PolicyActivationView>
  policyCommand<P extends PolicyCommandPath>(
    path: P,
    body?: PolicyCommandBody<P>,
    signal?: AbortSignal,
  ): Promise<PolicyCommandAnswer<P>>
  getActivity(
    search?: ActivitySearch,
    signal?: AbortSignal,
    workClass?: ReadWorkClass,
  ): Promise<ActivityView>
  getActivityPermissionReadiness(
    signal?: AbortSignal,
    workClass?: ReadWorkClass,
  ): Promise<ActivityPermissionReadinessView>
  getActivityConsent(signal?: AbortSignal, workClass?: ReadWorkClass): Promise<ActivityConsentView>
  /**
   * Fetch the whole write plan as one file. `onRows` hears how many changes
   * have arrived so far, counted from the body's line feeds.
   */
  downloadActivityWritePlan(
    format: WritePlanFormat,
    signal?: AbortSignal,
    onRows?: (rows: number) => void,
  ): Promise<WritePlanFile>
  getActivityTransitions(
    eventId: string,
    afterSequence?: number,
    signal?: AbortSignal,
    workClass?: ReadWorkClass,
  ): Promise<ActivityTransitionsView>
  activityCommand(
    path: ActivityCommandPath,
    body?: unknown,
    signal?: AbortSignal,
  ): Promise<ActivityView | undefined>
  /** Try once more a write that stopped trying, from its Activity row (#2245). */
  retryFieldEffect(planId: string, signal?: AbortSignal): Promise<void>
  logout(signal?: AbortSignal): Promise<void>
  changePassword(value: PasswordChange, signal?: AbortSignal): Promise<void>
  logoutOthers(signal?: AbortSignal): Promise<void>
  /** Whether Find this book is offered for a work, and its current link (#1477). */
  getOwnerLinkView(
    address: WorkAddress,
    signal?: AbortSignal,
    workClass?: ReadWorkClass,
  ): Promise<OwnerLinkView>
  /** Ask one source; the cards stay with the server, which hands back positions. */
  searchOwnerLink(request: OwnerSearchRequest, signal?: AbortSignal): Promise<OwnerSearchView>
  /** Link the work to one card of the search; the key is reused when the same attempt is retried. */
  chooseOwnerLink(
    searchId: string,
    choice: { position: number; scope: OwnerLinkScope },
    idempotencyKey: string,
    signal?: AbortSignal,
  ): Promise<OwnerLinkChange>
  withdrawOwnerLink(
    address: WorkAddress,
    linkRowId: string,
    idempotencyKey: string,
    signal?: AbortSignal,
  ): Promise<OwnerLinkChange>
  /** Decide an identifiers file against a saved library; nothing is recorded (#1478). */
  previewIdentifiers(
    connection: string,
    library: string,
    file: Blob,
    signal?: AbortSignal,
  ): Promise<IdentifierPreviewView>
  /** Whether a preview was imported, after an import whose answer was lost. */
  getIdentifierPreviewStatus(
    previewId: string,
    signal?: AbortSignal,
  ): Promise<IdentifierPreviewStatusView>
  /** Link every will-link row of the preview; the key is reused only to replay this import. */
  importIdentifiers(
    previewId: string,
    idempotencyKey: string,
    signal?: AbortSignal,
  ): Promise<IdentifierImportedView>
  /** How many of an import's links are still current, read when its Details open. */
  getIdentifierImport(
    importId: string,
    signal?: AbortSignal,
    workClass?: ReadWorkClass,
  ): Promise<IdentifierImportStatusView>
  withdrawIdentifierImport(
    importId: string,
    idempotencyKey: string,
    signal?: AbortSignal,
  ): Promise<IdentifierImportWithdrawalView>
}

export interface CsrfTokenStore {
  current(): string | undefined
  renew(signal?: AbortSignal): Promise<string>
}
export interface HttpClientOptions {
  csrf: CsrfTokenStore
  buildIdentity?: string
  fetch?: typeof globalThis.fetch
  onSessionExpired?: () => void
  onBuildMismatch?: () => void
}

export class ApiError extends Error {
  constructor(
    readonly status: number,
    readonly code: string,
    // Why a refusal applies, where the code has reasons: `offer_changed` says
    // whether the work waits for its check or the field's offer changed (#1355).
    readonly reason: string | null = null,
    // When a refused search may be asked again, and which way it failed
    // (`review-error-v1`, #1477).
    readonly retryAt: number | null = null,
    readonly kind: string | null = null,
  ) {
    super(`Review API request failed (${String(status)}: ${code})`)
    this.name = 'ApiError'
  }
}
// Each failure class below carries a type-only private brand. Without it the
// class is the same type as ApiError (or Error), so TypeScript can collapse a
// union of failures into the wrong one. Nothing is added at runtime.
export class SessionExpiredError extends ApiError {
  declare private readonly nominal: never
  constructor() {
    super(401, 'session_expired')
    this.name = 'SessionExpiredError'
  }
}
export class CsrfRenewedError extends ApiError {
  declare private readonly nominal: never
  constructor() {
    super(403, 'csrf_renewed')
    this.name = 'CsrfRenewedError'
  }
}
export const sessionRefreshedCopy = 'Your session was refreshed. Press again.'
export const refusalCopy = (error: unknown, fallback: string) =>
  error instanceof CsrfRenewedError ? sessionRefreshedCopy : fallback
export class BuildMismatchError extends ApiError {
  declare private readonly nominal: never
  constructor() {
    super(409, 'frontend_build_mismatch')
    this.name = 'BuildMismatchError'
  }
}
// The network lost a read, or a command that writes nothing, before any answer
// arrived. Deliberately not an ApiError: nothing is uncertain, and no caller's
// ApiError branch changes meaning (#1754).
export class NetworkUnavailableError extends Error {
  declare private readonly nominal: never
  constructor() {
    super('The server could not be reached.')
    this.name = 'NetworkUnavailableError'
  }
}
export class AmbiguousMutationError extends ApiError {
  declare private readonly nominal: never
  constructor() {
    super(0, 'mutation_outcome_unknown')
    this.name = 'AmbiguousMutationError'
  }
}
// Where a 2xx response failed: the decoder's `reason@at`, or for a named check
// on an unsafe answer `invariant@<its code>`. The message stays the ApiError
// one, so no pointer reaches the page.
export interface ResponseFailure {
  readonly operation: string
  readonly responseStatus: number
  readonly at: string
  readonly reason: string
}
// A read, or a side-effect-free command, whose 2xx body the decoder refused.
export class ResponseDecodeError extends ApiError implements ResponseFailure {
  readonly operation: string
  readonly responseStatus: number
  readonly at: string
  readonly reason: string
  constructor({ operation, responseStatus, at, reason }: ResponseFailure) {
    super(502, 'invalid_response')
    this.name = 'ResponseDecodeError'
    this.operation = operation
    this.responseStatus = responseStatus
    this.at = at
    this.reason = reason
  }
}
// An unsafe request answered 2xx with a body the browser cannot read: the write
// may have committed, so it is reported as uncertain like a lost answer.
export class UncertainMutationError extends AmbiguousMutationError implements ResponseFailure {
  readonly operation: string
  readonly responseStatus: number
  readonly at: string
  readonly reason: string
  constructor({ operation, responseStatus, at, reason }: ResponseFailure) {
    super()
    this.name = 'UncertainMutationError'
    this.operation = operation
    this.responseStatus = responseStatus
    this.at = at
    this.reason = reason
  }
}
const decoders = responseDecoders as Readonly<
  Record<OperationKey, Readonly<Record<string, D<unknown> | undefined>>>
>
// Server codes proven to be raised before any handler body runs, so an unsafe
// request answered with one of them changed nothing. The sole member comes from
// the session dependency; tests pin that proof on both sides.
export const PRE_CALL_SERVER_CODES: ReadonlySet<string> = new Set(['react_assets_unavailable'])
// Whether an unsafe write may have committed although it answered a failure.
export const uncertainWriteOutcome = (error: unknown) =>
  error instanceof AmbiguousMutationError ||
  (error instanceof ApiError && error.status >= 500 && !PRE_CALL_SERVER_CODES.has(error.code))

const csrfPattern = /^[A-Za-z0-9_-]{32,128}$/
const buildPattern = /^[0-9a-f]{64}$/

export class PageCsrfTokenStore implements CsrfTokenStore {
  private token?: string
  constructor(
    initialToken: string | undefined,
    private readonly fetchPage: (signal?: AbortSignal) => Promise<Response> = async (signal) =>
      fetch(window.location.href, {
        cache: 'no-store',
        credentials: 'same-origin',
        ...(signal ? { signal } : {}),
      }),
  ) {
    if (initialToken && csrfPattern.test(initialToken)) this.token = initialToken
  }
  current() {
    return this.token
  }
  async renew(signal?: AbortSignal): Promise<string> {
    const response = await this.fetchPage(signal)
    if (response.status === 401) throw new SessionExpiredError()
    if (!response.ok) throw new ApiError(response.status, 'csrf_renewal_failed')
    const page = new DOMParser().parseFromString(await response.text(), 'text/html')
    const token = page.body.dataset.csrfToken
    page.body.removeAttribute('data-csrf-token')
    if (!token || !csrfPattern.test(token)) throw new ApiError(502, 'invalid_csrf_renewal')
    this.token = token
    return token
  }
}

// An expired session signs in again and returns to the page it was on; the
// server accepts only a workspace page as the return path (#1371).
export const signInLocation = (location: Pick<Location, 'pathname' | 'search'> = window.location) =>
  `/login?next=${encodeURIComponent(location.pathname + location.search)}`

export class ReviewApiClient implements ReviewHttp {
  private readonly fetch: typeof globalThis.fetch
  private readonly onSessionExpired: () => void
  private readonly onBuildMismatch: () => void
  private readonly buildIdentity: string | undefined
  private sessionExpiryReported = false
  private sessionExpiryNavigationScheduled = false
  // Set while signing out: a 401 then is the sign-out itself, so the shell's
  // own navigation to /login is the only one (#1588). Once a logout has
  // succeeded the mark stays; a refused one replays any expiry it held back.
  private signingOut = false
  private signedOut = false
  private expiryWhileSigningOut = false
  // Set while a password change is in flight: the change ends every other
  // session, so a parallel request may answer 401 although this browser stays
  // signed in on its new session. Unlike the sign-out mark it always clears:
  // success discards a held expiry, and any failure replays it.
  private changingPassword = false
  private expiryWhileChangingPassword = false
  // Moves when a password change gives this browser its new session. A 401
  // for a request that left before then answers the replaced session.
  private sessionGeneration = 0
  constructor(private readonly options: HttpClientOptions) {
    this.fetch = options.fetch ?? globalThis.fetch.bind(globalThis)
    this.onSessionExpired =
      options.onSessionExpired ?? (() => window.location.assign(signInLocation()))
    this.onBuildMismatch = options.onBuildMismatch ?? (() => undefined)
    this.buildIdentity =
      options.buildIdentity && buildPattern.test(options.buildIdentity)
        ? options.buildIdentity
        : undefined
  }

  async getLibrary(
    search: LibrarySearch,
    signal?: AbortSignal,
    workClass: ReadWorkClass = 'foreground',
  ) {
    const p = new URLSearchParams({ lens: search.lens })
    if (search.q) p.set('q', search.q)
    if (search.cursor) p.set('cursor', search.cursor)
    return mapLibrary(await this.read(`/api/v1/library?${p}`, signal, workClass))
  }
  async getLibraryProgress(signal?: AbortSignal, workClass: ReadWorkClass = 'foreground') {
    return mapLibraryProgress(await this.read('/api/v1/library/progress', signal, workClass))
  }
  // The address is the one the library row handed back, followed rather than
  // rebuilt: an item id may hold any character a target permits, and only the
  // server that escaped it knows how. It is followed only when it is the report
  // route on this origin, so the body is decoded as a report before it is
  // mapped as one; any other address fails closed without a request (#1686).
  async getReportDetail(
    detailUrl: string,
    signal?: AbortSignal,
    workClass: ReadWorkClass = 'foreground',
  ) {
    if (
      new URL(detailUrl, 'http://local').origin !== 'http://local' ||
      matchOperation('GET', detailUrl) !== 'GET /api/v1/library/report'
    )
      throw new ResponseDecodeError({
        operation: 'GET /api/v1/library/report',
        responseStatus: 0,
        at: '',
        reason: 'unexpected_operation',
      })
    // The guard above proved that the address names the report operation.
    return mapReportDetail(
      await this.read(detailUrl as `/api/v1/library/report?${string}`, signal, workClass),
    )
  }
  // The settings and appearance answers are decoded whole; the settings view
  // is the document itself, with no mapping and no named check (#1689).
  async getSettings(signal?: AbortSignal, workClass: ReadWorkClass = 'foreground') {
    return await this.read('/api/v1/settings', signal, workClass)
  }
  async getAppearance(signal?: AbortSignal, workClass: ReadWorkClass = 'foreground') {
    return await this.read('/api/v1/appearance', signal, workClass)
  }
  async writeSettings(value: SettingsWrite, signal?: AbortSignal) {
    return this.mutate(
      '/api/v1/settings',
      value,
      signal,
      undefined,
      'PATCH',
      false,
      false,
      settingsView,
    )
  }
  // Reviewer access is decoded whole (#1690). Every command, including the
  // model test, maps its answer inside `mutate`: an answer that fails decoding
  // or a named check is uncertain, never a refusal. The test writes nothing,
  // so that is the conservative direction (ADR-0091).
  async getReviewerAccess(signal?: AbortSignal, workClass: ReadWorkClass = 'foreground') {
    return mapReviewerAccess(await this.read('/api/v1/reviewer-access', signal, workClass))
  }
  async refreshOpenRouter(signal?: AbortSignal, task?: ReviewerTask) {
    return this.mutate(
      `/api/v1/reviewer-access/openrouter/refresh?task=${task ?? 'cover_observation'}`,
      {},
      signal,
      undefined,
      'POST',
      false,
      false,
      reviewerAccess,
    )
  }
  async configureOpenRouter(
    value: {
      expected_revision: number
      api_key: string
      model?: string
      task?: ReviewerTask
      spending?: SpendingAnswer
    },
    signal?: AbortSignal,
  ) {
    return this.mutate(
      '/api/v1/reviewer-access/openrouter',
      value,
      signal,
      undefined,
      'PUT',
      false,
      false,
      reviewerAccess,
    )
  }
  async getReviewerLabAccess(signal?: AbortSignal, workClass: ReadWorkClass = 'foreground') {
    // Decoded whole; the generated decoder ties each family to its engine.
    return this.read('/api/v1/reviewer-access/labs', signal, workClass)
  }
  async configureLab(
    engine: LabEngine,
    value: {
      expected_revision: number
      api_key: string
      family?: ModelFamily
      task?: ReviewerTask
      spending?: SpendingAnswer
    },
    signal?: AbortSignal,
  ) {
    return this.mutate(
      engine === 'anthropic'
        ? '/api/v1/reviewer-access/anthropic'
        : '/api/v1/reviewer-access/openai',
      value,
      signal,
      undefined,
      'PUT',
      false,
      false,
    )
  }
  async clearLab(engine: LabEngine, expectedRevision: number, signal?: AbortSignal) {
    return this.mutate(
      engine === 'anthropic'
        ? '/api/v1/reviewer-access/anthropic'
        : '/api/v1/reviewer-access/openai',
      { expected_revision: expectedRevision },
      signal,
      undefined,
      'DELETE',
      false,
      false,
    )
  }
  async testDescriptionModel(
    value: { expected_revision: number; api_key: string; model: string },
    signal?: AbortSignal,
  ) {
    return this.mutate(
      '/api/v1/reviewer-access/description-model/test',
      value,
      signal,
      undefined,
      'POST',
      false,
      false,
      (answer) => mapDescriptionMetadata(answer),
    )
  }
  async testTasteModel(
    value: { expected_revision: number; api_key: string; model: string },
    signal?: AbortSignal,
    task: TasteTask = 'cover_taste_build',
  ) {
    return this.mutate(
      task === 'cover_taste_build'
        ? '/api/v1/reviewer-access/taste-model/test'
        : '/api/v1/reviewer-access/judge-model/test',
      { ...value, task },
      signal,
      undefined,
      'POST',
      false,
      false,
      (answer) => mapCoverMetadata(answer),
    )
  }
  async clearOpenRouter(expectedRevision: number, signal?: AbortSignal) {
    return this.mutate(
      '/api/v1/reviewer-access/openrouter',
      { expected_revision: expectedRevision },
      signal,
      undefined,
      'DELETE',
      false,
      false,
      reviewerAccess,
    )
  }
  async selectReviewer(
    engine: null,
    expectedRevision: number,
    signal?: AbortSignal,
    task?: ReviewerTask,
  ) {
    return this.mutate(
      '/api/v1/reviewer-access/selection',
      { engine, expected_revision: expectedRevision, ...(task ? { task } : {}) },
      signal,
      undefined,
      'PUT',
      false,
      false,
      reviewerAccess,
    )
  }
  async getReviewerSpending(signal?: AbortSignal, workClass: ReadWorkClass = 'foreground') {
    return this.read('/api/v1/reviewer-spending', signal, workClass)
  }
  async setMonthlyLimit(value: { limit: number | null; expected_revision: number }) {
    return this.mutate(
      '/api/v1/reviewer-spending/limit',
      value,
      undefined,
      undefined,
      'PUT',
      false,
      false,
    )
  }
  async askUntilTheLimit(expectedRevision: number) {
    return this.mutate(
      '/api/v1/reviewer-spending/ask',
      { expected_revision: expectedRevision },
      undefined,
      undefined,
      'POST',
      false,
      false,
    )
  }
  async getCovers(
    view: CoverTab,
    at: { cursor?: string; cover?: string; q?: string; show?: string } = {},
    signal?: AbortSignal,
    workClass: ReadWorkClass = 'foreground',
  ) {
    const p = new URLSearchParams({ view })
    if (at.cursor) p.set('cursor', at.cursor)
    if (at.cover) p.set('cover', at.cover)
    if (at.q) p.set('q', at.q)
    if (at.show) p.set('show', at.show)
    return await this.read(`/api/v1/covers?${p}`, signal, workClass)
  }
  async getDuplicates(
    match: DuplicatesMatch,
    signal?: AbortSignal,
    workClass: ReadWorkClass = 'foreground',
  ) {
    const p = new URLSearchParams({ match })
    return await this.read(`/api/v1/library/duplicates?${p}`, signal, workClass)
  }
  async getNameVariants(signal?: AbortSignal, workClass: ReadWorkClass = 'foreground') {
    return await this.read('/api/v1/library/names', signal, workClass)
  }
  async getNameGroups(
    at: { connection: string; library: string; role: NameRole; cursor?: string | undefined },
    signal?: AbortSignal,
    workClass: ReadWorkClass = 'foreground',
  ) {
    const p = new URLSearchParams({ connection: at.connection, library: at.library, role: at.role })
    if (at.cursor) p.set('cursor', at.cursor)
    return await this.read(`/api/v1/library/names/groups?${p}`, signal, workClass)
  }
  async getNameWorks(
    at: {
      connection: string
      library: string
      role: NameRole
      form: string
      cursor?: string | undefined
    },
    signal?: AbortSignal,
    workClass: ReadWorkClass = 'foreground',
  ) {
    const p = new URLSearchParams({
      connection: at.connection,
      library: at.library,
      role: at.role,
      form: at.form,
    })
    if (at.cursor) p.set('cursor', at.cursor)
    return await this.read(`/api/v1/library/names/works?${p}`, signal, workClass)
  }
  async getGenreList(
    library: string | undefined,
    signal?: AbortSignal,
    workClass: ReadWorkClass = 'foreground',
  ) {
    if (!library) return await this.read('/api/v1/library/genres', signal, workClass)
    const p = new URLSearchParams({ library })
    return await this.read(`/api/v1/library/genres?${p}`, signal, workClass)
  }
  async getGenreUnknown(
    at: { library: string } & ({ cursor: string } | { name: string }),
    signal?: AbortSignal,
    workClass: ReadWorkClass = 'foreground',
  ) {
    const p = new URLSearchParams(at)
    return await this.read(`/api/v1/library/genres/unknown?${p}`, signal, workClass)
  }
  async searchGenres(
    at: { library: string; q: string },
    signal?: AbortSignal,
    workClass: ReadWorkClass = 'foreground',
  ) {
    const p = new URLSearchParams(at)
    return await this.read(`/api/v1/library/genres/search?${p}`, signal, workClass)
  }
  async getGenreWorks(
    at: { library: string; name: string; page?: number },
    signal?: AbortSignal,
    workClass: ReadWorkClass = 'foreground',
  ) {
    const p = new URLSearchParams({ library: at.library, name: at.name })
    if (at.page !== undefined) p.set('page', String(at.page))
    return await this.read(`/api/v1/library/genres/works?${p}`, signal, workClass)
  }
  // A change carries its idempotency key and the revision it read, so a CSRF
  // renewal sends it again and a second send replays the first.
  async changeGenreList(change: GenreChange, idempotencyKey: string, signal?: AbortSignal) {
    return this.mutate('/api/v1/library/genres/changes', change, signal, {
      'idempotency-key': idempotencyKey,
    })
  }
  // One application under one idempotency key: a CSRF renewal sends it again,
  // and a second send resumes the works the first did not reach.
  async applyGenreAnswer(request: GenreApplyRequest, idempotencyKey: string, signal?: AbortSignal) {
    return this.mutate('/api/v1/library/genres/apply', request, signal, {
      'idempotency-key': idempotencyKey,
    })
  }
  // Retrying stopped writes twice retries nothing more, so a CSRF renewal
  // sends it again.
  async retryGenreApplication(applicationId: string, signal?: AbortSignal) {
    return this.mutate(
      `/api/v1/library/genres/applications/${encodeURIComponent(applicationId)}/retry`,
      undefined,
      signal,
      undefined,
      'POST',
      true,
    )
  }
  async getFileHealth(
    kind: FileHealthKind | undefined,
    page: number,
    filters: Pick<LibrarySearch, 'q' | 'library'> = {},
    signal?: AbortSignal,
    workClass: ReadWorkClass = 'foreground',
  ) {
    const p = new URLSearchParams({ ...(kind ? { kind } : {}), page: String(page) })
    if (filters.q) p.set('q', filters.q)
    if (filters.library) p.set('library', filters.library)
    return mapFileHealth(await this.read(`/api/v1/library/file-health?${p}`, signal, workClass))
  }
  async getFileCensus(page: number, signal?: AbortSignal, workClass: ReadWorkClass = 'foreground') {
    return await this.read(`/api/v1/library/file-census?page=${String(page)}`, signal, workClass)
  }
  async getCoverCalibration(signal?: AbortSignal, workClass: ReadWorkClass = 'foreground') {
    return await this.read('/api/v1/covers/calibration', signal, workClass)
  }
  async getTasteProfile(signal?: AbortSignal, workClass: ReadWorkClass = 'foreground') {
    return mapTasteProfile(await this.read('/api/v1/covers/taste', signal, workClass))
  }
  async getTastePreview(
    protection: TasteProtection,
    signal?: AbortSignal,
    workClass: ReadWorkClass = 'foreground',
  ) {
    const p = new URLSearchParams({ protection })
    return mapTastePreview(await this.read(`/api/v1/covers/taste/preview?${p}`, signal, workClass))
  }
  async retryTasteBuild(buildId: string, signal?: AbortSignal) {
    return this.mutate(
      '/api/v1/covers/taste/retry',
      { build_id: buildId },
      signal,
      undefined,
      'POST',
      false,
      false,
      mapTasteProfile,
    )
  }
  async retryTasteJudge(version: number, signal?: AbortSignal) {
    return this.mutate(
      '/api/v1/covers/taste/suggestions/retry',
      { version },
      signal,
      undefined,
      'POST',
      false,
      false,
      mapTasteProfile,
    )
  }
  async editTasteRule(version: number, edit: TasteRuleEdit, signal?: AbortSignal) {
    return this.mutate(
      '/api/v1/covers/taste/rules',
      { version, ...edit } satisfies TasteRuleRequest,
      signal,
      undefined,
      'POST',
      false,
      false,
      mapTasteProfile,
    )
  }
  async getAttention(
    search: AttentionSearch,
    signal?: AbortSignal,
    workClass: ReadWorkClass = 'foreground',
  ) {
    const p = new URLSearchParams()
    if (search.q) p.set('q', search.q)
    if (search.cursor) p.set('cursor', search.cursor)
    return mapAttention(
      await this.read(
        `/api/v1/attention${p.size ? (`?${p}` satisfies `?${string}`) : ''}`,
        signal,
        workClass,
      ),
    )
  }
  async getCaseDetail(id: string, signal?: AbortSignal, workClass: ReadWorkClass = 'foreground') {
    return mapCaseDetail(
      await this.read(`/api/v1/review-cases/${encodeURIComponent(id)}`, signal, workClass),
    )
  }

  async getCaseSuccessor(
    id: string,
    signal?: AbortSignal,
    workClass: ReadWorkClass = 'foreground',
  ) {
    const value = await this.read(
      `/api/v1/review-cases/${encodeURIComponent(id)}/successor`,
      signal,
      workClass,
    )
    return value.review_case_id
  }
  async getEvidence(
    id: string,
    cursor?: string,
    signal?: AbortSignal,
    workClass: ReadWorkClass = 'foreground',
  ) {
    const p = new URLSearchParams({ limit: '50' })
    if (cursor) p.set('cursor', cursor)
    return mapEvidence(
      await this.read(
        `/api/v1/review-cases/${encodeURIComponent(id)}/evidence?${p}`,
        signal,
        workClass,
      ),
    )
  }
  async getHistory(id: string, signal?: AbortSignal, workClass: ReadWorkClass = 'foreground') {
    return mapHistory(
      await this.read(`/api/v1/review-cases/${encodeURIComponent(id)}/history`, signal, workClass),
    )
  }
  // The answer is decoded as a consideration, never null, before it is mapped.
  async retryCoverConsideration(id: string, signal?: AbortSignal) {
    return this.mutate(
      `/api/v1/review-cases/${encodeURIComponent(id)}/cover-considerations/retry`,
      undefined,
      signal,
      undefined,
      'POST',
      false,
      false,
      (value) => mapCoverConsideration(value),
    )
  }
  async getPreparation(signal?: AbortSignal, workClass: ReadWorkClass = 'foreground') {
    return mapPreparation(await this.read('/api/v1/review-preparation', signal, workClass))
  }
  // Scan and retry answer the library's progress; every other control answers
  // the whole preparation view.
  async preparationAction(
    path: PreparationActionPath,
    signal?: AbortSignal,
  ): Promise<PreparationProgress | PreparationView> {
    const progress = /(?:^|\/)(?:scan|retry)$/.test(path)
    return this.mutate(
      `/api/v1/review-preparation/${path}`,
      undefined,
      signal,
      undefined,
      'POST',
      false,
      false,
      // `value` is either command's decoded answer; the path, not the type,
      // says which, so each branch narrows to its own.
      (value) =>
        progress ? (value as PreparationProgress) : mapPreparation(value as PreparationDto),
    )
  }
  // The expected generation makes a resend a refusal, never a second raise, so
  // a CSRF-renewed press is sent once more (#1018). The command still writes.
  async retryProviderRecovery(expectedGeneration: number, signal?: AbortSignal) {
    return this.mutate(
      '/api/v1/provider-recovery/retry',
      { expected_generation: expectedGeneration },
      signal,
      undefined,
      'POST',
      true,
      false,
      settingsView,
    )
  }
  async dismissPreparation(runId: string, signal?: AbortSignal) {
    return this.mutate(
      '/api/v1/review-preparation/dismiss',
      { run_id: runId },
      signal,
      undefined,
      'POST',
      false,
      false,
      (value) => mapPreparation(value),
    )
  }
  // The confirmation is mapped inside `mutate`, so one the browser cannot read,
  // or one naming another case, is an uncertain outcome rather than a refusal
  // a same-key Retry would only repeat (#1688).
  async recordDecision(id: string, command: DecisionCommand, signal?: AbortSignal) {
    const map = (value: DecisionAcknowledgementDto) => mapDecisionAcknowledgement(value, id)
    if (command.authoredDescription) {
      return this.mutate(
        `/api/v1/review-cases/${encodeURIComponent(id)}/description-advice/selection`,
        {
          candidate_id: command.authoredDescription.candidateId,
          binding: command.authoredDescription.binding,
        },
        signal,
        { 'idempotency-key': command.idempotencyKey },
        'POST',
        false,
        false,
        map,
      )
    }
    const {
      idempotencyKey,
      proposalId,
      targetFingerprint,
      offerDigest,
      selectedValue,
      destination,
      outcome,
      considerationId,
      coverConfirmation,
      expectedDecisionId,
    } = command
    return this.mutate(
      `/api/v1/review-cases/${encodeURIComponent(id)}/decisions`,
      {
        destination,
        outcome,
        proposal_id: proposalId,
        selected_value: selectedValue ?? null,
        target_fingerprint: targetFingerprint,
        offered_alternatives_digest: offerDigest,
        consideration_id: considerationId ?? null,
        cover_confirmation: coverConfirmation ?? null,
        expected_decision_id: expectedDecisionId ?? null,
      },
      signal,
      { 'idempotency-key': idempotencyKey },
      'POST',
      false,
      false,
      map,
    )
  }
  // The decoder holds the one value the answer may carry (`queued: true`).
  async retryDescriptionAdvice(id: string, signal?: AbortSignal) {
    await this.mutate(
      `/api/v1/review-cases/${encodeURIComponent(id)}/description-advice/retry`,
      {},
      signal,
    )
  }
  async returnToAutomatic(id: string, destination: string, signal?: AbortSignal) {
    await this.mutate(
      `/api/v1/review-cases/${encodeURIComponent(id)}/fields/${encodeURIComponent(destination)}/return-to-automatic`,
      undefined,
      signal,
    )
  }
  async getPolicyState(signal?: AbortSignal, workClass: ReadWorkClass = 'foreground') {
    return await this.read('/api/v1/metadata-policy/state', signal, workClass)
  }
  async getPreviewPosture(signal?: AbortSignal, workClass: ReadWorkClass = 'foreground') {
    return await this.read('/api/v1/metadata-policy/preview-mode', signal, workClass)
  }
  async getAutomaticSafety(signal?: AbortSignal, workClass: ReadWorkClass = 'foreground') {
    return await this.read('/api/v1/metadata-policy/automatic-safety', signal, workClass)
  }
  async getPreviewSample(signal?: AbortSignal, workClass: ReadWorkClass = 'foreground') {
    return await this.read(
      '/api/v1/metadata-policy/preview-mode/outcomes?limit=10',
      signal,
      workClass,
    )
  }
  async getPolicyTransition(signal?: AbortSignal, workClass: ReadWorkClass = 'foreground') {
    // The decoder accepts `null`: no transition has run.
    return await this.read('/api/v1/metadata-policy/transition', signal, workClass)
  }
  // A preview writes nothing, so an answer that fails decoding or a named check
  // is a 502, never an uncertain write (#1692).
  async previewPolicy(draft: PolicyDraft, signal?: AbortSignal) {
    return this.mutate(
      '/api/v1/metadata-policy/preview',
      draft,
      signal,
      undefined,
      'POST',
      true,
      true,
      (value) => mapPolicyPreview(value),
    )
  }
  // The activation may have committed, so an answer for another policy is an
  // uncertain write, not a refusal (ADR-0091 P-X3).
  async activatePolicy(request: PolicyActivationRequest, signal?: AbortSignal) {
    return this.mutate(
      '/api/v1/metadata-policy/activate',
      request,
      signal,
      undefined,
      'POST',
      false,
      false,
      (value) => {
        const activation = value
        if (activation.policy_id !== request.policy_id)
          throw new ApiError(502, 'invalid_policy_activation_response')
        return activation
      },
    )
  }
  // Every path is decoded by its operation's decoder before `mutate` returns;
  // `mutate`'s answer for the path is `PolicyCommandAnswer<P>` by definition.
  async policyCommand<P extends PolicyCommandPath>(
    path: P,
    body?: PolicyCommandBody<P>,
    signal?: AbortSignal,
  ): Promise<PolicyCommandAnswer<P>> {
    const writesNothing = path === 'validate'
    return this.mutate(
      `/api/v1/metadata-policy/${path}`,
      body,
      signal,
      undefined,
      'POST',
      writesNothing,
      writesNothing,
    )
  }
  async getActivity(
    search?: ActivitySearch,
    signal?: AbortSignal,
    workClass: ReadWorkClass = 'foreground',
  ): Promise<ActivityView> {
    const p = new URLSearchParams()
    if (search) {
      if (search.q) p.set('q', search.q)
      p.set('event_type', search.eventType)
      if (search.result) p.set('result', search.result)
      p.set('range_days', String(search.rangeDays))
      p.set('page', String(search.page))
      p.set('page_size', String(search.pageSize))
    }
    return mapActivity(
      await this.read(
        `/api/v1/activity${p.size ? (`?${p}` satisfies `?${string}`) : ''}`,
        signal,
        workClass,
      ),
    )
  }

  async getActivityPermissionReadiness(
    signal?: AbortSignal,
    workClass: ReadWorkClass = 'foreground',
  ): Promise<ActivityPermissionReadinessView> {
    return await this.read('/api/v1/activity/permission-readiness', signal, workClass)
  }

  async downloadActivityWritePlan(
    format: WritePlanFormat,
    signal?: AbortSignal,
    onRows?: (rows: number) => void,
  ): Promise<WritePlanFile> {
    // Fetched rather than linked, so a stale tab, an expired session and a
    // refusal surface as they do for every read (#1336).
    const response = await this.request<Response>(
      `/api/v1/activity/write-plan?format=${format}`,
      { headers: { 'X-ML-Work-Class': 'foreground' }, ...(signal ? { signal } : {}) },
      { unsafe: false, raw: true },
    )
    const type = format === 'csv' ? 'text/csv;charset=utf-8' : 'application/json'
    const filename = `mechanical-librarian-write-plan.${format}`
    const reader = response.body?.getReader()
    if (!reader) return { blob: await response.blob(), filename }
    const chunks: Uint8Array[] = []
    let lines = 0
    try {
      for (;;) {
        const { done, value } = await reader.read()
        if (done) break
        chunks.push(value)
        for (const byte of value) if (byte === 10) lines += 1
        // Each change is one line, after the head's one line.
        onRows?.(Math.max(lines - 1, 0))
      }
    } catch (error) {
      // A connection that ends mid-file is never a complete file.
      if (error instanceof DOMException && error.name === 'AbortError') throw error
      throw new NetworkUnavailableError()
    }
    return { blob: new Blob(chunks as BlobPart[], { type }), filename }
  }

  async getActivityConsent(
    signal?: AbortSignal,
    workClass: ReadWorkClass = 'foreground',
  ): Promise<ActivityConsentView> {
    return await this.read('/api/v1/activity/consent-state', signal, workClass)
  }

  async getActivityTransitions(
    eventId: string,
    afterSequence?: number,
    signal?: AbortSignal,
    workClass: ReadWorkClass = 'foreground',
  ): Promise<ActivityTransitionsView> {
    const query: '' | `?${string}` =
      afterSequence === undefined ? '' : `?after_sequence=${String(afterSequence)}`
    return await this.read(
      `/api/v1/activity/${encodeURIComponent(eventId)}/transitions${query}`,
      signal,
      workClass,
    )
  }
  // Consent and revoke answer the decoded Activity view, mapped inside `mutate`
  // so a failed named check is uncertain. Field-effects pause and resume
  // document only 204; `request()` refuses a body from either as an uncertain
  // write (`no_decoder`) before `map` could see it (#1731).
  async activityCommand(
    path: ActivityCommandPath,
    body?: unknown,
    signal?: AbortSignal,
  ): Promise<ActivityView | undefined> {
    const url: `/api/v1/${ActivityCommandPath}` = `/api/v1/${path}`
    return this.mutate(url, body, signal, undefined, 'POST', false, false, mapActivity)
  }
  async retryFieldEffect(planId: string, signal?: AbortSignal) {
    await this.mutate(`/api/v1/field-effects/${planId}/retry`, undefined, signal)
  }
  async logout(signal?: AbortSignal) {
    this.signingOut = true
    try {
      await this.mutate('/api/v1/session/logout', undefined, signal)
      this.signingOut = this.signedOut = true
    } catch (error) {
      if (!(error instanceof SessionExpiredError) && !this.signedOut) {
        this.signingOut = false
        if (this.expiryWhileSigningOut) this.reportSessionExpiry()
      }
      throw error
    }
  }

  // Never sent again after a CSRF challenge: the owner presses again. The new
  // session's token is not in the answer, so the page token is renewed after
  // the change; a failed renewal is left to the next unsafe request.
  async changePassword(value: PasswordChange, signal?: AbortSignal) {
    this.changingPassword = true
    try {
      await this.mutate('/api/v1/session/password', value, signal)
    } catch (error) {
      const held = this.expiryWhileChangingPassword
      this.changingPassword = this.expiryWhileChangingPassword = false
      if (held) this.reportSessionExpiry()
      throw error
    }
    this.changingPassword = this.expiryWhileChangingPassword = false
    this.sessionGeneration += 1
    try {
      await this.options.csrf.renew(signal)
    } catch {
      // The next unsafe request renews the token itself.
    }
  }

  // Ends every other session and leaves this one, its cookie and its CSRF
  // token as they were, so nothing is renewed or held back afterwards. Never
  // sent again after a CSRF challenge: the owner presses again.
  async logoutOthers(signal?: AbortSignal) {
    await this.mutate('/api/v1/session/logout-others', undefined, signal)
  }

  async getOwnerLinkView(
    address: WorkAddress,
    signal?: AbortSignal,
    workClass: ReadWorkClass = 'foreground',
  ) {
    const { connection, library, item } = address
    const p = new URLSearchParams({ connection, library, item })
    return mapOwnerLinkView(await this.read(`/api/v1/library/link?${p}`, signal, workClass))
  }
  // A search writes nothing the owner keeps, so an unreadable answer is a 502;
  // it is never sent twice, because a second request counts against the hour.
  async searchOwnerLink(request: OwnerSearchRequest, signal?: AbortSignal) {
    return this.mutate(
      '/api/v1/library/find/searches',
      request,
      signal,
      undefined,
      'POST',
      false,
      true,
      (value) => mapOwnerSearch(value, request),
    )
  }
  async chooseOwnerLink(
    searchId: string,
    choice: { position: number; scope: OwnerLinkScope },
    idempotencyKey: string,
    signal?: AbortSignal,
  ) {
    return this.mutate(
      `/api/v1/library/find/searches/${encodeURIComponent(searchId)}/choice`,
      choice,
      signal,
      { 'idempotency-key': idempotencyKey },
      'POST',
      false,
      false,
      (value) => mapOwnerLinkChange(value, choice.scope === 'work' ? null : 'link'),
    )
  }
  async withdrawOwnerLink(
    address: WorkAddress,
    linkRowId: string,
    idempotencyKey: string,
    signal?: AbortSignal,
  ) {
    return this.mutate(
      '/api/v1/library/link/withdraw',
      {
        connection: address.connection,
        library: address.library,
        item: address.item,
        link_row_id: linkRowId,
      },
      signal,
      { 'idempotency-key': idempotencyKey },
      'POST',
      false,
      false,
      (value) => mapOwnerLinkChange(value, 'withdraw'),
    )
  }

  // A preview records nothing and replaces the session's earlier one, so a
  // CSRF renewal sends it again and an unreadable answer is a 502. The file
  // goes as its own bytes: the server reads strict UTF-8 itself (#1478).
  async previewIdentifiers(connection: string, library: string, file: Blob, signal?: AbortSignal) {
    return this.mutate(
      `/api/v1/libraries/${encodeURIComponent(connection)}/${encodeURIComponent(library)}/identifier-previews`,
      file,
      signal,
      undefined,
      'POST',
      true,
      true,
      mapIdentifierPreview,
    )
  }
  async getIdentifierPreviewStatus(previewId: string, signal?: AbortSignal) {
    return mapIdentifierPreviewStatus(
      await this.read(`/api/v1/identifier-previews/${encodeURIComponent(previewId)}`, signal),
    )
  }
  async importIdentifiers(previewId: string, idempotencyKey: string, signal?: AbortSignal) {
    return this.mutate(
      `/api/v1/identifier-previews/${encodeURIComponent(previewId)}/import`,
      undefined,
      signal,
      { 'idempotency-key': idempotencyKey },
    )
  }
  async getIdentifierImport(
    importId: string,
    signal?: AbortSignal,
    workClass: ReadWorkClass = 'foreground',
  ) {
    const value = await this.read(
      `/api/v1/identifier-imports/${encodeURIComponent(importId)}`,
      signal,
      workClass,
    )
    if (value.still_linked > value.linked || (value.withdrawn && value.still_linked > 0))
      throw new ApiError(502, 'contradictory_identifier_import')
    return value
  }
  async withdrawIdentifierImport(importId: string, idempotencyKey: string, signal?: AbortSignal) {
    return this.mutate(
      `/api/v1/identifier-imports/${encodeURIComponent(importId)}/withdraw`,
      undefined,
      signal,
      { 'idempotency-key': idempotencyKey },
    )
  }

  // Recording a use twice is the same use, so a CSRF renewal sends it again.
  async recordLibraryVisit(listing: LibraryListing | null, signal?: AbortSignal) {
    await this.mutate('/api/v1/library/visit', { listing }, signal, undefined, 'POST', true)
  }

  async getUpgradeNotice(signal?: AbortSignal, workClass: ReadWorkClass = 'foreground') {
    return await this.read('/api/v1/upgrade-notice', signal, workClass)
  }
  // One dismissal per regeneration, so a CSRF renewal sends it again; a
  // notice another tab dismissed or a newer regeneration replaced is a 409
  // `stale` refusal.
  async dismissUpgradeNotice(regenerationId: string, signal?: AbortSignal) {
    await this.mutate(
      `/api/v1/upgrade-notice/${encodeURIComponent(regenerationId)}/dismiss`,
      undefined,
      signal,
      undefined,
      'POST',
      true,
    )
  }

  async getRestorePoint(signal?: AbortSignal, workClass: ReadWorkClass = 'foreground') {
    return await this.read('/api/v1/restore-point', signal, workClass)
  }
  // The delete names the revision it read, and a second one finds none kept,
  // so a CSRF renewal sends it again; a changed or unsafe restore point is a
  // 409 refusal.
  async deleteRestorePoint(expectedRevision: string, signal?: AbortSignal) {
    await this.mutate(
      '/api/v1/restore-point',
      { expected_revision: expectedRevision },
      signal,
      undefined,
      'DELETE',
      true,
    )
  }

  private async read<P extends RoutablePath<'GET'>>(
    path: P,
    signal?: AbortSignal,
    workClass: ReadWorkClass = 'foreground',
  ) {
    return this.request<RequestAnswer<'GET', P>>(
      path,
      { headers: { 'X-ML-Work-Class': workClass }, ...(signal ? { signal } : {}) },
      { unsafe: false },
    )
  }
  // `map` runs on the decoded answer of the operation. A named check it
  // fails on a request that may have written is uncertain, never a refusal.
  private async mutate<
    P extends RoutablePath<M>,
    M extends HttpMethod = 'POST',
    T = RequestAnswer<M, P>,
  >(
    path: P,
    body?: unknown,
    signal?: AbortSignal,
    extraHeaders?: HeadersInit,
    method: M | 'POST' = 'POST',
    sideEffectFree = false,
    writesNothing = false,
    map?: (value: DecodedAnswer<M, P>) => T,
    // `NoInfer`: without `map`, `T` stays the path's answer; a caller's
    // expected type cannot widen it (#1730).
  ): Promise<NoInfer<T> | NoContent<M, P>> {
    if (!this.buildIdentity) {
      this.onBuildMismatch()
      throw new BuildMismatchError()
    }
    const headers = new Headers(extraHeaders)
    headers.set('x-ml-build-identity', this.buildIdentity)
    // A file is sent as its own bytes, as plain text (#1478); every other body is JSON.
    const file = body instanceof Blob
    if (body !== undefined)
      headers.set('content-type', file ? 'text/plain; charset=utf-8' : 'application/json')
    // `sideEffectFree` only lets a CSRF-renewed request be sent again;
    // `writesNothing` says the command changes nothing, so an answer that fails
    // decoding or a named check is a 502 rather than an uncertain write (#1685).
    return await this.request<DecodedAnswer<M, P>, T | NoContent<M, P>>(
      path,
      {
        method,
        headers,
        ...(body !== undefined ? { body: file ? body : JSON.stringify(body) } : {}),
        ...(signal ? { signal } : {}),
      },
      {
        unsafe: true,
        resend: sideEffectFree || headers.has('idempotency-key'),
        uncertain: !writesNothing,
        ...(map ? { map } : {}),
      },
    )
  }
  // A 403 `csrf` challenge renews the page token once. Only a request that is
  // safe to repeat -- idempotency-keyed or side-effect free -- is then sent
  // once more; every other one, and a resend refused again, asks the owner to
  // press again (#1018).
  private async request<V, R = V>(
    path: string,
    init: RequestInit,
    {
      unsafe,
      resend = false,
      uncertain = false,
      map,
      raw = false,
    }: {
      unsafe: boolean
      resend?: boolean
      uncertain?: boolean
      map?: (value: V) => R
      /** Answer the checked response itself: a file, never a decoded body. */
      raw?: boolean
    },
  ): Promise<R> {
    // A write the network lost may have landed. Only the network calls make
    // that ambiguous: a TypeError from decoding or `map` is a defect and
    // propagates unchanged (#1685). A lost read, or a lost command that writes
    // nothing, is a plain network failure (#1754).
    const network = async <R>(call: () => Promise<R>) => {
      try {
        return await call()
      } catch (error) {
        if (error instanceof TypeError)
          throw unsafe && uncertain ? new AmbiguousMutationError() : new NetworkUnavailableError()
        throw error
      }
    }
    const send = (token?: string) => {
      const headers = new Headers(init.headers)
      if (token) headers.set('x-csrf-token', token)
      return network(() =>
        this.fetch(path, { ...init, headers, credentials: 'same-origin', cache: 'no-store' }),
      )
    }
    const session = this.sessionGeneration
    let response = await send(unsafe ? this.options.csrf.current() : undefined)
    if (unsafe && response.status === 403 && (await challengeCode(response)) === 'csrf') {
      let token: string
      try {
        token = await network(() => this.options.csrf.renew(init.signal ?? undefined))
      } catch (error) {
        if (error instanceof SessionExpiredError) this.reportSessionExpiry()
        throw error
      }
      if (!resend) throw new CsrfRenewedError()
      response = await send(token)
      if (response.status === 403 && (await challengeCode(response)) === 'csrf')
        throw new CsrfRenewedError()
    }
    const responseBuild = response.headers.get('x-ml-build-identity')
    if (responseBuild && this.buildIdentity && responseBuild !== this.buildIdentity) {
      this.onBuildMismatch()
      throw new BuildMismatchError()
    }
    if (response.status === 401) {
      this.reportSessionExpiry(session)
      throw new SessionExpiredError()
    }
    if (!response.ok) {
      const error = await structuredError(response)
      if (
        error.code === 'browser_build_mismatch' ||
        error.code === 'frontend_build_mismatch' ||
        error.code === 'build_identity_mismatch'
      ) {
        this.onBuildMismatch()
        throw new BuildMismatchError()
      }
      // A start that is checking its database answers in the server's place
      // (#2852). A write that met it is a lost answer, as when nothing was
      // listening: the owner is told to check, never that it was recorded.
      if (uncertain && error.status === 503 && error.code === 'checking')
        throw new AmbiguousMutationError()
      throw error
    }
    if (raw) return response as R
    const method = init.method ?? 'GET'
    const operation = matchOperation(method, path)
    const failed = (at: string, reason: string) => {
      const failure = {
        operation: operation ?? `${method} ${path}`,
        responseStatus: response.status,
        at,
        reason,
      }
      return uncertain ? new UncertainMutationError(failure) : new ResponseDecodeError(failure)
    }
    // Every 2xx answer is decoded by its operation's decoder for that status
    // (#1731). Only an operation with no decoder documents a 204 and nothing
    // else, so a 204 is accepted from it alone, and its answer type
    // (`RequestAnswer`) is `undefined`. Any other 2xx no decoder covers -- an
    // undocumented status, a body from a 204-only operation -- fails closed:
    // uncertain for a write that may have landed, otherwise a 502.
    if (response.status === 204 && operation === undefined) return undefined as R
    const decoder =
      operation === undefined ? undefined : decoders[operation][String(response.status)]
    if (decoder === undefined) throw failed('', 'no_decoder')
    let value: unknown
    try {
      value = await response.json()
    } catch {
      // Only a write that may have landed is uncertain. A command that writes
      // nothing cannot have, so an unreadable answer to it is a 502, as for a
      // read (#1731).
      if (uncertain) throw new AmbiguousMutationError()
      throw new ApiError(502, 'invalid_json_response')
    }
    try {
      value = decoder(value, '')
    } catch (error) {
      if (error instanceof DecodeFailure) throw failed(error.at, error.reason)
      throw error
    }
    // The one place the answer takes its type (#1730). `read` and `mutate` name
    // `V` as the decoded answer of their path: the answer of the operation
    // `OperationOf` resolves the path to, which is the operation `matchOperation`
    // picked above (a test holds the two together for every operation). So the
    // decoder that just ran returned `V`. Without `map`, `R` is `V`: `read`
    // names no `R`, and `mutate`'s `T` defaults to its path's answer and cannot
    // be inferred from its caller (a 204 answer is returned above).
    if (!map) return value as R
    try {
      return map(value as V)
    } catch (error) {
      if (uncertain && error instanceof ApiError) throw failed(error.code, 'invariant')
      throw error
    }
  }

  private reportSessionExpiry(session = this.sessionGeneration) {
    if (session !== this.sessionGeneration) return
    if (this.signingOut) {
      this.expiryWhileSigningOut = true
      return
    }
    if (this.changingPassword) {
      this.expiryWhileChangingPassword = true
      return
    }
    if (this.sessionExpiryReported) return
    this.sessionExpiryReported = true
    if (this.sessionExpiryNavigationScheduled) return
    this.sessionExpiryNavigationScheduled = true
    // All callers still reject with SessionExpiredError. The next task lets
    // their promise handlers attach before document navigation takes over.
    window.setTimeout(() => this.onSessionExpired(), 0)
  }
}

const record = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value)

// The checks the reviewer-access schema cannot state (ADR-0091); the decoder
// has already enforced every field (#1690). A status must fit the slot that
// carries it (X40-X43 and the three `reviewerStatus` rows).
const openRouterStates = new Set<ReviewerState>([
  'unconfigured',
  'configured',
  'usable',
  ...reviewerFailureCodes,
])
const openRouterFailures = new Set<ReviewerState>(reviewerFailureCodes)
// The OpenRouter model grammar on the status model, which the schema cannot
// carry as a pattern (X43).
const openRouterModel =
  /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\/[A-Za-z0-9][A-Za-z0-9._-]{0,190}(?::[A-Za-z0-9][A-Za-z0-9._-]{0,31})?$/u
const reviewerStatus = (value: ReviewerEngineStatus) => {
  const { state, reason, model, tier } = value
  const named = model !== null && openRouterModel.test(model)
  return (
    openRouterStates.has(state) &&
    (state === 'unconfigured'
      ? model === null && tier === null && reason === null
      : state === 'configured'
        ? tier === null &&
          ((named && reason === null) || (model === null && reason === 'not_selected'))
        : state === 'usable'
          ? named && tier !== null && reason === null
          : openRouterFailures.has(state) && named && tier === null && reason === state)
  )
}

// A catalogue price is a decimal in [0, 1000000]: the persisted `bounded_price`
// grammar, which no schema keyword states (X45 and the two price rows).
const boundedPrice = (price: string) =>
  price.trim() !== '' &&
  Number.isFinite(Number(price)) &&
  Number(price) >= 0 &&
  Number(price) <= 1000000

const mapDescriptionMetadata = <T extends DescriptionModelMetadata>(value: T): T => {
  if (
    ![value.prompt_price, value.completion_price, value.request_price].every(
      (price) => price === null || boundedPrice(price),
    )
  )
    throw new ApiError(502, 'invalid_description_metadata')
  return value
}

const mapCoverMetadata = (value: CoverModelMetadata): CoverModelMetadata => {
  if (
    ![value.prompt_price, value.completion_price, value.image_price, value.request_price].every(
      (price) => price === null || boundedPrice(price),
    )
  )
    throw new ApiError(502, 'invalid_cover_metadata')
  return value
}

// The profile shown is the newest version, kept as its first row; a built
// profile's rules are numbered from 1 in section order, an edited one's keep
// their numbers with gaps; a failure is named exactly when the build failed
// (#1372).
const tasteSections = lits<TasteSection>()([
  'drawn_to',
  'avoid',
  'trade_offs',
  'keep_or_switch',
] as const)
export const mapTasteProfile = (value: TasteProfileView): TasteProfileView => {
  const { profile, versions, build } = value
  const rules = profile?.rules ?? []
  const first = versions[0]
  if (
    (profile === null) !== (first === undefined) ||
    (profile !== null &&
      (profile.version !== first?.version ||
        profile.kind !== first.kind ||
        (profile.kind === 'built' && profile.built_at !== first.created_at))) ||
    versions.some(
      (row, index) => index > 0 && row.version >= (versions[index - 1]?.version ?? 0),
    ) ||
    new Set(rules.map((rule) => rule.number)).size !== rules.length ||
    rules.some(
      (rule, index) =>
        (profile?.kind === 'built' && rule.number !== index + 1) ||
        tasteSections.indexOf(rule.section) <
          tasteSections.indexOf(rules[index - 1]?.section ?? 'drawn_to'),
    ) ||
    (build !== null &&
      ((build.state === 'failed') !== (build.failure !== null) ||
        (build.retry_after !== null) !==
          (build.failure === 'ceiling' || build.failure === 'unknown_charge'))) ||
    // A stopped judge names when it resumes, and only then (#1372 PR 4b).
    (value.judge.stopped === null) !== (value.judge.retry_after === null) ||
    value.confirmed.confirmed > value.confirmed.suggested
  )
    throw new ApiError(502, 'invalid_taste_profile')
  return value
}

// The preview's own invariants: it ends at five switches or 100 covers
// checked, finds no more than it checked, and says it is a rerun only of a
// switch it found (#1372 PR 5, K7).
export const mapTastePreview = (value: TastePreviewView): TastePreviewView => {
  if (
    value.found.length > value.checked ||
    ((value.found.length === 5 || value.checked === 100) && value.state !== 'done') ||
    (value.rerun && value.found.length === 0) ||
    new Set(value.found.map((item) => item.review_case_id)).size !== value.found.length
  )
    throw new ApiError(502, 'invalid_taste_preview')
  return value
}

// The editor's request-side checks (#1372 PR 2 S12): the server is the
// authority and refuses anything these let through, such as hidden characters.
export const tasteRuleMaximum = 400
export const tasteCodePoints = (value: string) => Array.from(value).length
// The canonical spelling the server admits: NFC, whitespace collapsed, trimmed.
export const normalizeTasteRule = (value: string) =>
  value.normalize('NFC').replace(/\s+/gu, ' ').trim()
const tasteAddress = /(https?:|www\.|:\/\/|[\\/][\w-]+[\\/])/i
export type TasteRuleRefusal = 'rule_empty' | 'rule_too_long' | 'address' | 'profile_full'
// What a normalised rule text is refused for, if anything, beside the other
// rules it would join (`replacing` is the rule it rewrites, if any).
export const tasteRuleRefusal = (
  text: string,
  rules: readonly { number: number; text: string }[],
  replacing: number | null,
): TasteRuleRefusal | null => {
  if (text === '') return 'rule_empty'
  if (tasteCodePoints(text) > tasteRuleMaximum) return 'rule_too_long'
  if (tasteAddress.test(text)) return 'address'
  const kept = rules.filter((rule) => rule.number !== replacing).map((rule) => rule.text)
  const all = [...kept, text]
  const words = all.reduce((total, rule) => total + rule.split(' ').length, 0)
  const characters = all.reduce((total, rule) => total + tasteCodePoints(rule), 0)
  return words > 1_200 || characters > 8_192 ? 'profile_full' : null
}

// The measured-cost accounting (X44), its prices (X45) and one row per model
// and task (X46).
const mapCostEvidence = ({ models }: ReviewerAccessView['cost_evidence']): void => {
  const seen = new Set<string>()
  for (const row of models) {
    if (
      row.requests_attempted !== row.requests_selected ||
      row.requests_completed + row.requests_failed !== row.requests_attempted ||
      row.works > row.requests_selected ||
      (row.task === 'description' && row.distinct_images !== 0) ||
      !boundedPrice(row.total_cost_usd) ||
      !boundedPrice(row.per_1000_usd) ||
      Math.abs(
        Number(row.per_1000_usd) - (Number(row.total_cost_usd) / row.requests_attempted) * 1000,
      ) > 1e-9 ||
      seen.has(`${row.model}/${row.task}`)
    )
      throw new ApiError(502, 'invalid_cost_evidence')
    seen.add(`${row.model}/${row.task}`)
  }
}

const mapReviewerAccess = (value: ReviewerAccessView): ReviewerAccessView => {
  if (!reviewerStatus(value.openrouter)) throw new ApiError(502, 'invalid_reviewer_access_response')
  if (value.description !== null && !reviewerStatus(value.description))
    throw new ApiError(502, 'invalid_description_reviewer')
  mapCostEvidence(value.cost_evidence)
  // Cover prices are observed for exactly the saved OpenRouter cover model.
  const prices = value.cover_metadata
  if (
    prices !== null &&
    (value.mapping?.engine !== 'openrouter' ||
      prices.model !== value.mapping.model ||
      ![
        prices.prompt_price,
        prices.completion_price,
        prices.image_price,
        prices.request_price,
      ].every((price) => price === null || boundedPrice(price)))
  )
    throw new ApiError(502, 'invalid_cover_metadata')
  if (value.description_metadata !== null) mapDescriptionMetadata(value.description_metadata)
  // Taste and judge prices are observed for exactly the saved OpenRouter model.
  for (const [mapping, metadata] of [
    [value.taste_mapping, value.taste_metadata],
    [value.judge_mapping, value.judge_metadata],
  ] as const) {
    if (metadata === null) continue
    if (mapping?.engine !== 'openrouter' || mapping.model !== metadata.model)
      throw new ApiError(502, 'invalid_taste_metadata')
    mapCoverMetadata(metadata)
  }
  return value
}
const reviewerAccess = (value: ReviewerAccessView) => mapReviewerAccess(value)

// A settings answer is decoded before `mutate` hands it here; the decoder
// fills a library's omitted language list with its default, the empty list.
const settingsView = (value: SettingsView) => value
// The media-health and provider-outcome lists are decoded with the document
// that carries them (report, works list, case detail, evidence); these only
// rename (#1688).
const mapMediaHealth = (value: readonly MediaHealthDto[]): MediaHealthObservationView[] =>
  value.map(({ bound, cited, expected, kind, observed, tracks }) => ({
    bound,
    cited,
    expected,
    kind,
    observed,
    tracks,
  }))

const mapFileHealth = (value: FileHealthDto): FileHealthView => ({
  counts: value.counts,
  works: value.works,
  total: value.total,
  items: value.items.map((work) => ({
    key: JSON.stringify([work.connection, work.library, work.item]),
    address: { connection: work.connection, library: work.library, item: work.item },
    title: work.title,
    authors: work.authors,
    libraryName: work.library_display_name,
    link: work.link,
    mediaHealth: mapMediaHealth(work.media_health),
    ebookEncrypted: work.ebook_encrypted,
    preparation: work.preparation,
    excluded: work.excluded,
  })),
})

const mapProviderOutcome = (value: ProviderOutcomeDto): ProviderOutcomeView => ({
  companionIsbn: value.companion_isbn,
  coverOnly: value.cover_only,
  providerRequests: value.provider_requests,
  laneKind: value.lane_kind,
  anchored: value.anchored,
  provider: value.provider,
  reason: value.reason,
  status: value.status,
})
// Formats any target or proposed value. It throws nothing: a value decoded
// to `unknown` reads as unavailable rather than as a shape to decode.
// An owner's clear carries no value; it reads as what happened (#1523).
export const CLEARED_TEXT = 'Cleared'
export const isClear = (value: { kind: string } | null | undefined) => value?.kind === 'empty'
export const displayValue = (value: unknown): string =>
  value === null
    ? 'Unavailable'
    : typeof value === 'string' || typeof value === 'boolean'
      ? String(value)
      : Array.isArray(value)
        ? value.map(displayValue).join(' · ')
        : // A series membership reads `Name (position)`, as Activity states it.
          record(value) && typeof value.name === 'string'
          ? `${value.name}${typeof value.sequence === 'string' && value.sequence ? ` (${value.sequence})` : ''}`
          : 'Unavailable'
// A target field that holds no value says whether Audiobookshelf has none or
// could not be read, in Audiobookshelf's own name (#1286).
export const EMPTY_TARGET_TEXT = 'Not set in Audiobookshelf'
export const targetValueText = (
  state: TargetFieldState,
  value: ResponseSchema<'_TargetField'>['value'],
) =>
  state === 'value'
    ? displayValue(value)
    : state === 'missing' || state === 'null' || state === 'empty'
      ? EMPTY_TARGET_TEXT
      : 'Could not be read from Audiobookshelf'

// The checks the preview schema cannot state (ADR-0091): the decoder has
// already enforced every field.
const mapPolicyPreview = (value: PolicyPreviewView): PolicyPreviewView => {
  for (const library of value.libraries) {
    // P-X1: one comparison per sampled case.
    if (library.comparisons.length !== library.cases.length)
      throw new ApiError(502, 'invalid_policy_preview_comparisons')
    // P-X2: both sides of a comparison describe the same field.
    for (const comparison of library.comparisons)
      for (const field of comparison.fields)
        if (field.active.field !== field.draft.field)
          throw new ApiError(502, 'invalid_policy_preview_field')
  }
  return value
}
// The decoder holds the acknowledgement's shape; the confirmed case must be the
// one the decision was recorded on (ADR-0091).
const mapDecisionAcknowledgement = (
  value: DecisionAcknowledgementDto,
  reviewCaseId: string,
): DecisionAcknowledgementView => {
  const { confirmation } = value
  if (confirmation.status === 'unavailable') return { ...value, confirmation }
  const detail = mapCaseDetail(confirmation.case)
  if (detail.id !== reviewCaseId) throw new ApiError(502, 'invalid_decision_confirmation')
  return { ...value, confirmation: { status: 'confirmed', case: detail } }
}

type PreparationDto = ResponseSchema<'_PreparationResponse'>
// The checks the preparation schema cannot state (ADR-0091): the decoder has
// already enforced every field.
const preparationPresentation = (value: NonNullable<PreparationDto['presentation']>) => {
  const { passage, total } = value
  if (
    passage.searches_finished > passage.read ||
    passage.compared > passage.searches_finished ||
    passage.checked > passage.compared ||
    passage.ready > passage.checked
  )
    throw new ApiError(502, 'invalid_preparation_passage_order')
  if (new Set(value.triggers.map(({ trigger }) => trigger)).size !== value.triggers.length)
    throw new ApiError(502, 'invalid_preparation_trigger')
  if (value.triggers.some((trigger) => trigger.last_accepted_at < trigger.first_accepted_at))
    throw new ApiError(502, 'invalid_preparation_trigger')
  const terminal = ['completed_clean', 'completed_with_failures', 'dismissed'].includes(value.state)
  if (
    Object.values(passage).some((count) => count > total) ||
    value.active_books.length + value.active_overflow > total ||
    value.updated_at < value.started_at ||
    (terminal && (value.completed_at === null || value.completed_at < value.started_at)) ||
    (!terminal && value.completed_at !== null)
  )
    throw new ApiError(502, 'invalid_preparation_passage_total')
}
export const mapPreparation = (value: PreparationDto): PreparationView => {
  if (value.presentation !== null) preparationPresentation(value.presentation)
  return value
}
// The check the activity schema cannot state (ADR-0091); the decoder has
// already enforced every field (#1691). A recovery's failure reasons are in
// ascending order (`mapActivity.failure-reasons-order`).
export const mapActivity = (value: ActivityDto): ActivityDisplayView => {
  for (const { failure_reasons: reasons } of value.provider_recovery)
    if (reasons.some((reason, position) => position > 0 && (reasons[position - 1] ?? '') > reason))
      throw new ApiError(502, 'invalid_provider_recovery_failure_reasons')
  return value
}

// The decoder holds each member; a review scope must agree with the media kind
// and the recording bases beside it (ADR-0091). A running-time match leaves no
// chapter basis, so the two notes never meet (#1723).
const mapAudiobookReviewScope = (
  value: 'work' | 'recording' | null,
  mediaKind: MediaKind,
  basis: RecordingIdentityBasisDto | null,
  admission: RecordingAdmissionBasisDto | null,
  match: RecordingMatchBasisDto | null = null,
): 'work' | 'recording' | null => {
  if (
    (!['m4b', 'm4a', 'mp3'].includes(mediaKind) && value !== null) ||
    ((basis !== null || admission !== null || match !== null) && value !== 'recording') ||
    (basis !== null && (admission !== null || match !== null))
  )
    throw new ApiError(502, 'inconsistent_audiobook_review_scope')
  return value
}

const mapRecordingAdmissionBasis = (
  value: RecordingAdmissionBasisDto | null,
): RecordingAdmissionBasisView | null =>
  value === null
    ? null
    : {
        basis: value.basis,
        searched: {
          title: value.searched.title,
          authors: value.searched.authors,
          isbn: value.searched.isbn,
        },
        provider: value.provider,
        candidate: value.candidate,
      }

const mapRecordingMatchBasis = (
  value: RecordingMatchBasisDto | null,
): RecordingMatchBasisView | null =>
  value === null
    ? null
    : {
        provider: value.provider,
        candidate: value.candidate,
        source: value.source,
        fileSeconds: value.file_seconds,
        providerSeconds: value.provider_seconds,
        bandSeconds: value.band_seconds,
        wholeMinutes: value.whole_minutes,
        titleMatch: value.title_match,
        seriesName: value.series_name,
        seriesNumbered: value.series_numbered,
        seriesKept: value.series_kept,
      }

// The report detail, the works list and the case detail are decoded centrally
// (#1686, #1688), so their mappers only rename; the audiobook scope keeps the
// checks the schema cannot state.
export const mapReportDetail = (value: ReportDetailDto): ReportDetailView => ({
  chapters: value.chapters.map((chapter) => ({
    endMilliseconds: chapter.end_milliseconds,
    ordinal: chapter.ordinal,
    startMilliseconds: chapter.start_milliseconds,
    title: chapter.title,
  })),
  chaptersTruncated: value.chapters_truncated,
  coverPresent: value.embedded_cover.present,
  coverSurface: value.embedded_cover.surface,
  evidence: value.evidence.map((claim) => ({
    basis: claim.basis,
    passage: claim.passage,
    kind: claim.kind,
    role: claim.role,
    state: claim.state,
    value: claim.value,
  })),
  evidenceTruncated: value.evidence_truncated,
  connection: value.connection,
  item: value.item,
  library: value.library,
  libraryDisplayName: value.library_display_name ?? value.library,
  mediaHealth: mapMediaHealth(value.media_health),
  sidecarsSetAside: value.sidecars_set_aside,
  recordingIdentityBasis: value.recording_identity_basis,
  recordingAdmissionBasis: mapRecordingAdmissionBasis(value.recording_admission_basis),
  audiobookReviewScope: mapAudiobookReviewScope(
    value.audiobook_review_scope,
    value.media_kind,
    value.recording_identity_basis,
    value.recording_admission_basis,
  ),
  mediaKind: value.media_kind,
  providerSources: value.provider_sources.map(mapProviderOutcome),
  providerEvidence: value.provider_evidence.map((claim) => ({
    candidate: claim.candidate,
    kind: claim.kind,
    provider: claim.provider,
    role: claim.role,
    state: claim.state,
    value: claim.value,
  })),
  providerEvidenceTruncated: value.provider_evidence_truncated,
  reportId: value.report_id,
  title: value.title,
})

const mapLibraryCounts = (value: LibraryCountsDto): LibraryCounts => ({
  attention: value.needs_attention,
  all: value.all,
  clear: value.no_attention_needed,
  notMatched: value.not_matched,
  failed: value.preparation_failed,
  flagged: value.flagged,
  new: value.new,
})

const mapLibraryProgress = (value: LibraryProgressDto): LibraryProgressView => ({
  totals: mapLibraryCounts(value.totals),
  libraries: value.libraries.map((library) => ({
    connection: library.connection,
    library: library.library,
    libraryDisplayName: library.library_display_name,
    counts: mapLibraryCounts(library.counts),
  })),
  fields: value.fields.map((field) => ({
    destination: field.destination,
    needYou: field.need_you,
  })),
})

export const mapLibrary = (value: LibraryDto): LibraryView => ({
  lens: value.lens,
  listing: value.listing,
  ...(value.query ? { query: value.query } : {}),
  ...(value.next_cursor ? { nextCursor: value.next_cursor } : {}),
  ...(value.previous_cursor ? { previousCursor: value.previous_cursor } : {}),
  page: value.page,
  counts: mapLibraryCounts(value.counts),
  works: value.items.map((item) => {
    const preparation = item.preparation
    const summary = item.summary
    if (item.link !== null && fileLinkContradicts(item.link))
      throw new ApiError(502, 'contradictory_owner_link')
    return {
      id: item.review_case_id ?? item.work_id,
      ...(item.review_case_id ? { reviewCaseId: item.review_case_id } : {}),
      workId: item.work_id,
      title: item.title,
      authors: item.authors,
      library: item.library,
      libraryDisplayName: item.library_display_name ?? item.library,
      mediaKind: item.media_kind,
      attentionCount: item.attention_count,
      pinnedCount: item.pinned_count,
      attention: item.attention_state,
      detailUrl: item.detail_url,
      detailKind: item.detail_kind,
      preparation:
        preparation === null
          ? null
          : {
              attempt: preparation.attempt,
              checkGivenUp: preparation.check_given_up,
              diagnosticReference: preparation.diagnostic_reference,
              mediaHealth: mapMediaHealth(preparation.media_health),
              provider: preparation.provider,
              reason: preparation.reason,
              recovery: preparation.recovery,
              recoveryAttempt: preparation.recovery_attempt,
              stage: preparation.stage,
              status: preparation.status,
            },
      preparationOutcomes: item.preparation_outcomes.map(mapProviderOutcome),
      summary:
        summary === null
          ? null
          : {
              fields: summary.fields.map((field) => ({
                destination: field.destination,
                state: field.state,
                value: targetValueText(field.state, field.value),
                formatted: field.formatted,
              })),
              reason: summary.reason,
              state: summary.state,
            },
      ...(item.cover === null ? {} : { cover: mapLibraryCover(item.cover) }),
      valueFlags: item.value_flags.map(mapValueFlag),
      findOffered: item.find_offered,
      link:
        item.link === null
          ? null
          : { state: item.link.state, source: item.link.source, provider: item.link.provider },
    }
  }),
})

// The pairing the value-flag schema cannot state (ADR-0091): a credit label
// names a contributor list, and every other rule the title (#1334).
const mapValueFlag = (value: ResponseSchema<'_LibraryValueFlag'>): ValueFlagView => {
  const { destination, rule } = value
  if (destination === 'title' && rule !== 'credit_label') return { destination, rule }
  if (destination !== 'title' && rule === 'credit_label') return { destination, rule }
  throw new ApiError(502, 'invalid_value_flag')
}

// A cover is shown only from the route that serves the preview its report
// binds, named by that same digest, so a row cannot point the image elsewhere.
// The decoder holds the digest's form and the route prefix; this binds the two.
const mapLibraryCover = (value: LibraryCoverDto): LibraryCoverView => {
  const prefix = '/api/v1/library/cover?'
  if (new URLSearchParams(value.url.slice(prefix.length)).get('preview') !== value.preview_sha256)
    throw new ApiError(502, 'invalid_library_cover')
  return {
    previewSha256: value.preview_sha256,
    width: value.width,
    height: value.height,
    url: value.url,
  }
}

export const mapAttention = (value: AttentionDto): AttentionView => ({
  ...(value.query ? { query: value.query } : {}),
  ...(value.next_cursor ? { nextCursor: value.next_cursor } : {}),
  total: value.total,
  items: value.items.map((item) => ({
    id: item.review_case_id,
    destination: item.destination,
    title: item.title,
    authors: item.authors,
    library: item.library,
    libraryDisplayName: item.library_display_name ?? item.library,
    mediaKind: item.media_kind,
    classificationReason: item.classification_reason,
    ...(item.asked_again ? { askedAgain: item.asked_again } : {}),
    notices: item.notices,
    provenance: item.provenance,
    workAttentionCount: item.work_attention_count,
  })),
})

// The case-detail family is decoded centrally (#1688). Its mappers rename, and
// keep only the checks the schema cannot state, each named in ADR-0091.
// X49: a candidate's description is not blank. Its only owner is persisted.
const mapDescriptionCandidate = (value: DescriptionCandidateDto): DescriptionCandidateDto => {
  if (!value.output.description.trim()) throw new ApiError(502, 'invalid_description_text')
  return value
}
// One formatted copy beside each proposed value, and only a description's
// (ADR-0091, #1995).
const mapProposedFormatted = (field: ReviewFieldDto): readonly (string | null)[] => {
  if (
    field.proposed_formatted.length !== field.proposed_values.length ||
    (field.destination !== 'description' &&
      field.proposed_formatted.some((value) => value !== null))
  )
    throw new ApiError(502, 'invalid_proposed_formatted')
  return field.proposed_formatted
}

const mapDescriptionAdvice = (value: DescriptionAdviceView): DescriptionAdviceView => {
  if (value.application_outcome !== null && value.selection === null)
    throw new ApiError(502, 'invalid_description_application_outcome')
  const { candidate } = value
  if (candidate !== null) mapDescriptionCandidate(candidate)
  if (
    candidate !== null &&
    (candidate.attempt_id !== value.attempt_id ||
      candidate.engine !== value.engine ||
      candidate.model !== value.model)
  )
    throw new ApiError(502, 'invalid_description_candidate_binding')
  if ((value.selection === null) !== (value.selected_advice === null))
    throw new ApiError(502, 'invalid_description_selection')
  const { selection, selected_advice: selectedAdvice } = value
  if (selection !== null && selectedAdvice !== null) {
    const selectedCandidate = mapDescriptionCandidate(selectedAdvice.candidate)
    const selectedBinding = selection.binding
    if (
      !new RegExp(
        `^${selection.origin === 'human' ? 'human' : 'automatic'}_decision_[0-9a-f]{64}$`,
      ).test(selection.decision_id) ||
      selection.candidate_id !== selectedCandidate.candidate_id ||
      (Object.keys(selectedBinding) as (keyof DescriptionBindingDto)[]).some(
        (key) => selectedBinding[key] !== selectedAdvice.binding[key],
      )
    )
      throw new ApiError(502, 'invalid_description_selection')
  }
  return value
}

export const mapCaseDetail = (value: CaseDetailDto): CaseDetailView => {
  const { target } = value
  return {
    id: value.review_case_id,
    current: value.current,
    target: {
      connection: target.connection,
      library: target.library,
      libraryDisplayName: target.library_display_name ?? target.library,
      item: target.item,
      mediaKind: target.media_kind,
      title: target.title,
    },
    title: target.title,
    authors: target.authors,
    comparisonNotices: value.comparison_notices,
    mediaHealth: mapMediaHealth(value.media_health),
    sidecarsSetAside: value.sidecars_set_aside,
    recordingIdentityBasis: value.recording_identity_basis,
    recordingAdmissionBasis: mapRecordingAdmissionBasis(value.recording_admission_basis),
    recordingMatchBasis: mapRecordingMatchBasis(value.recording_match_basis),
    audiobookReviewScope: mapAudiobookReviewScope(
      value.audiobook_review_scope,
      target.media_kind,
      value.recording_identity_basis,
      value.recording_admission_basis,
      value.recording_match_basis,
    ),
    writesConsented: value.writes_consented,
    checking: value.checking,
    checkGivenUp: value.check_given_up,
    linkPending: value.link_pending,
    fields: value.fields.map(mapReviewField),
  }
}

// What the page says beside a current ISBN or ASIN the server read as not a
// valid one (#2429).
const notValidNote: Readonly<Partial<Record<string, string>>> = {
  isbn: 'Not a valid ISBN',
  asin: 'Not a valid ASIN',
}
const mapReviewField = (field: ReviewFieldDto): ReviewFieldView => ({
  classification: field.classification,
  classificationCause: field.classification_cause,
  classificationReason: field.classification_reason,
  destination: field.destination,
  // The decoder admits exactly [] or ['keep_current', 'accept'].
  decisionActions: field.decision_actions.length === 0 ? [] : ['keep_current', 'accept'],
  disposition: field.deterministic_disposition,
  editable: field.editable,
  effectCapability: field.effect_capability,
  needsAttention: field.needs_attention,
  manualHold: field.manual_hold,
  manualReturnRequested: field.manual_return_requested,
  manualReturnFailed: field.manual_return_failed,
  resumeFailed: field.resume_failed,
  askedAgain: field.asked_again,
  navigationRole: field.navigation_role,
  // An empty or unreadable current value says which, in Audiobookshelf's
  // name, rather than one word for both (#1286). A cover's value is an
  // artifact id, so it reads as the current cover, never as the id (#1363).
  currentValue:
    field.destination === 'cover' && field.current.state === 'value'
      ? 'Current cover'
      : targetValueText(field.current.state, field.current.value),
  currentRaw: field.current.value,
  currentFormatted: field.current.formatted ?? null,
  currentNote: field.current_not_valid ? (notValidNote[field.destination] ?? null) : null,
  proposedValues: field.proposed_values,
  proposedFormatted: mapProposedFormatted(field),
  choiceContexts: mapChoiceContexts(field.choice_contexts, field.proposed_values.length),
  proposalId: field.proposal_id,
  targetFingerprint: field.target_fingerprint,
  offerDigest: field.offer_digest,
  humanDecision: field.human_decision,
  inventoryRole: field.inventory_role,
  automaticDecision: field.automatic_decision,
  automaticWithheldReason: field.automatic_withheld_reason,
  automaticWithheldCondition: field.automatic_withheld_condition,
  earlierAutomaticValue: field.earlier_automatic_value,
  automaticSelectionSources: field.automatic_selection_sources,
  notices: field.notices,
  provenance: field.provenance,
  preservationOnly: field.preservation_only,
  corroborationSources: field.corroboration_sources,
  descriptionAdvice:
    field.description_advice === null ? null : mapDescriptionAdvice(field.description_advice),
  ownerControl: field.owner_control === null ? null : mapOwnerControl(field.owner_control),
  writtenByCase: field.written_by_case,
  noChangeRequired: field.no_change_required,
  restoreUnavailable: field.restore_unavailable,
  pin: field.pin,
  changeWritten: field.change_written,
  pinControl: field.pin_control,
  coverConsideration:
    field.cover_consideration === null ? null : mapCoverConsideration(field.cover_consideration),
  currentCoverSelectionArtifactId: field.current_cover_selection_artifact_id,
  currentCoverSelectionId: field.current_cover_selection_id,
  coverTasteSuggestion: field.cover_taste_suggestion,
})

const mapOwnerControl = ({
  entry,
  subset,
  names,
  series,
  clear,
  current,
  withdraw,
}: OwnerControlDto): OwnerControlView => ({
  entry:
    entry === null
      ? null
      : {
          maxCharacters: entry.max_characters,
          suggestions: entry.suggestions.map(({ rule, value }) => ({ rule, value })),
        },
  subset:
    subset === null
      ? null
      : {
          maxItems: subset.max_items,
          options: subset.options.map(({ value, current, proposed, previous }) => ({
            value,
            current,
            proposed,
            previous,
          })),
        },
  names:
    names === null
      ? null
      : {
          maxItems: names.max_items,
          maxCharacters: names.max_characters,
          previous: names.previous,
        },
  series:
    series === null
      ? null
      : {
          maxItems: series.max_items,
          maxCharacters: series.max_characters,
          maxNumberBytes: series.max_number_bytes,
          offered: series.offered,
          previous: series.previous,
          pinned: series.pinned,
        },
  clear,
  current,
  withdraw,
})

export const mapEvidence = (value: EvidenceDto): EvidenceView => ({
  items: value.items.map(({ destinations, language, observation, passage, role, source }) => ({
    destinations,
    language,
    observation,
    passage,
    role,
    source,
  })),
  missingLineageCount: value.missing_lineage_count,
  ...(value.next_cursor ? { nextCursor: value.next_cursor } : {}),
  sourceLedger: value.source_ledger.map(mapProviderOutcome),
})

const mapCoverHistoryItem = (
  item: Extract<HistoryDto['items'][number], { readonly consideration: unknown }>,
  index: number,
): HistoryItemView => {
  const occurredAt = item.occurred_at
  const { consideration, decision } = item
  const decisionOutcome = decision?.outcome
  const ownerOutcome =
    decisionOutcome === 'accept' ||
    decisionOutcome === 'keep_current' ||
    decisionOutcome === 'reject'
      ? decisionOutcome
      : undefined
  const automaticOutcome = decisionOutcome === 'candidate' ? decisionOutcome : undefined
  // X53: a cover decision is an owner choice or the automatic candidate.
  if (decisionOutcome !== undefined && !ownerOutcome && !automaticOutcome)
    throw new ApiError(502, `invalid_history_item_${String(index)}_decision_outcome`)
  // A picture is the cover this entry's own choice or keep named, never a
  // declined change's nor another entry's, as the server's model checks (#2276).
  const pictureUrl = item.picture_url
  if (
    pictureUrl !== null &&
    ((ownerOutcome !== 'accept' && ownerOutcome !== 'keep_current' && !automaticOutcome) ||
      (item.kind !== 'selected' && item.kind !== 'kept_incumbent') ||
      item.decision_id === null ||
      pictureUrl !==
        `/api/v1/covers/history-choice?${new URLSearchParams({
          case: item.review_case_id,
          consideration: item.consideration_id,
          decision: item.decision_id,
        }).toString()}`)
  )
    throw new ApiError(502, `invalid_history_item_${String(index)}_picture`)
  const { policy } = consideration
  return {
    category: 'cover',
    occurredAt,
    ...(automaticOutcome ? { automaticOutcome } : {}),
    candidateCount: consideration.candidates.length,
    ...(consideration.reviewer_model === null
      ? {}
      : { reviewerModel: consideration.reviewer_model }),
    outcome: item.kind,
    ...(ownerOutcome
      ? (() => {
          const chosen = consideration.candidates.find((candidate) =>
            ownerOutcome === 'keep_current'
              ? candidate.incumbent
              : ownerOutcome === 'accept' &&
                candidate.artifact_id === decision?.selected_value?.value,
          )
          return {
            ownerOutcome,
            ...(chosen?.match_state === 'match_not_confirmed'
              ? { ownerMatchUnconfirmed: true }
              : {}),
            ...(chosen?.match_reason === 'matched_book' ? { ownerMatchedBook: true } : {}),
          }
        })()
      : {}),
    ...(consideration.candidates.some((candidate) => candidate.match_reason === 'matched_book')
      ? { matchedBookOffered: true }
      : {}),
    policyReasons: policy === null ? [] : policy.reasons,
    ...(policy === null ? {} : { policyStatus: policy.status }),
    reviewerStatus: consideration.reviewer_status,
    supersedesAutomatic:
      decision?.outcome === 'candidate' && decision.supersedes_decision_id !== null,
    ...(pictureUrl === null ? {} : { pictureUrl }),
  }
}

// A copy stands beside a description value only (ADR-0091, #2003); a value
// without one is left without the key.
const mapHistoryFormatted = (item: {
  readonly destination: string
  readonly previous_value: { readonly value: unknown } | null
  readonly selected_value: { readonly value: unknown } | null
  readonly previous_formatted?: string | null
  readonly selected_formatted?: string | null
}): { previousFormatted?: string; selectedFormatted?: string } => {
  const pairs = [
    [item.previous_formatted ?? null, item.previous_value],
    [item.selected_formatted ?? null, item.selected_value],
  ] as const
  if (
    pairs.some(
      ([formatted, value]) =>
        formatted !== null &&
        (item.destination !== 'description' || value === null || value.value === null),
    )
  )
    throw new ApiError(502, 'invalid_history_formatted')
  const [[previousFormatted], [selectedFormatted]] = pairs
  return {
    ...(previousFormatted === null ? {} : { previousFormatted }),
    ...(selectedFormatted === null ? {} : { selectedFormatted }),
  }
}

const mapHistoryItem = (item: HistoryDto['items'][number], index: number): HistoryItemView => {
  if ('checkpoint' in item)
    return { category: 'transition', occurredAt: null, outcome: item.kind, reason: item.reason }
  // A cover item is told apart by its consideration; it carries no version of
  // its own, because its event's version stays in the store (#1847).
  if ('consideration' in item) return mapCoverHistoryItem(item, index)
  const occurredAt = item.occurred_at
  // Each other item kind has its own event schema, named by its version.
  if (item.schema_version === 'description-advice-history-v1')
    return {
      category: 'description',
      occurredAt,
      outcome: item.kind,
      state: item.state,
      model: item.model,
      engine: item.engine,
      candidate: item.candidate === null ? null : mapDescriptionCandidate(item.candidate),
      ...(item.formatted == null ? {} : { formatted: item.formatted }),
      ...(item.visible_text == null ? {} : { visibleText: item.visible_text }),
      selected: item.kind === 'description_selected',
      chosenBy:
        item.decision === null ? null : item.decision.origin === 'human' ? 'owner' : 'automatic',
    }
  // Only an owner decision states what it may go on to do; a retained F45
  // decision is the only one that carries a reason (#968).
  if (item.schema_version === 'human-decision-event-v2')
    return {
      category: 'owner',
      applicationReason: item.application_reason,
      outcome: item.outcome,
      occurredAt,
      destination: item.destination,
      previousValue: item.previous_value,
      selectedValue: item.selected_value,
      ...mapHistoryFormatted(item),
      ...(item.kept_from === null ? {} : { keptFrom: item.kept_from }),
      ...(item.kept_unoffered ? { keptUnoffered: true } : {}),
    }
  if (item.schema_version === 'automatic-decision-history-event-v1')
    return {
      category: 'automatic',
      outcome: item.outcome,
      occurredAt,
      destination: item.destination,
      previousValue: item.previous_value,
      selectedValue: item.selected_value,
      ...mapHistoryFormatted(item),
    }
  if (item.schema_version === 'matching-changed-history-event-v1')
    return { category: 'matching_changed', occurredAt, destination: item.destination }
  if (item.schema_version === 'owner-link-history-event-v2') {
    // A file link reads by its ISBN or ASIN, which it always names.
    if (fileLinkContradicts(item) || (item.source === 'file' && item.identifier === null))
      throw new ApiError(502, 'contradictory_owner_link')
    return {
      category: 'owner_link',
      occurredAt,
      kind: item.kind,
      source: item.source,
      withImport: item.with_import,
      identifier: item.identifier,
      provider: item.provider,
      scope: item.scope,
      title: item.title,
    }
  }
  // What is left is the preview event.
  return {
    category: 'preview',
    occurredAt,
    // The decoder holds each key to the disposition names (propertyNames).
    dispositions: Object.entries(item.dispositions).map(([outcome, count]) => ({
      count,
      outcome: outcome as PreviewDisposition,
    })),
  }
}

export const mapHistory = (value: HistoryDto): HistoryView => ({
  items: value.items.map(mapHistoryItem),
  ...(value.next_cursor ? { nextCursor: value.next_cursor } : {}),
})

// Each link state carries only the reason its line names (S29).
const linkReasonsByState: Readonly<Record<OwnerLinkState, readonly (OwnerLinkReason | null)[]>> = {
  linked: [null],
  preparing: [null],
  preparation_failed: [null],
  waiting: [null],
  contradicted: ['format', 'runtime', 'narrators', 'variant'],
  needs_replacing: ['missing', 'merged', 'source_disabled', 'medium_changed', 'not_an_isbn'],
}
// The checks the link view's schema cannot state: a work link names no
// identifier and a narrower one does, only waiting carries a retry, only
// Audible has marketplaces, and the lanes are the source's own.
// A link from an identifiers file names no source and no title, and is never
// a work link; a link from a search always names its source (#1478).
const fileLinkContradicts = (link: {
  source: 'search' | 'file'
  provider: OwnerLinkProvider | null
  title?: string | null
  scope?: OwnerLinkScope
}) =>
  link.source === 'file'
    ? link.provider !== null || (link.title ?? null) !== null || link.scope === 'work'
    : link.provider === null || link.title === null
export const mapOwnerLinkView = (value: OwnerLinkView): OwnerLinkView => {
  const { link } = value
  if (
    link !== null &&
    (fileLinkContradicts(link) ||
      (link.scope === 'work') !== (link.identifier === null) ||
      (link.retry_at !== null && link.state !== 'waiting') ||
      !linkReasonsByState[link.state].includes(link.reason))
  )
    throw new ApiError(502, 'contradictory_owner_link')
  for (const source of value.sources)
    if (
      (source.provider === 'audible_catalog') !== (source.marketplaces !== null) ||
      source.lanes.length === 0 ||
      (source.lanes.includes('asin') && source.provider !== 'audible_catalog') ||
      new Set(source.lanes).size !== source.lanes.length
    )
      throw new ApiError(502, 'contradictory_owner_link_source')
  if (new Set(value.sources.map((source) => source.provider)).size !== value.sources.length)
    throw new ApiError(502, 'contradictory_owner_link_source')
  return value
}
// A search answers the source and lane it was asked; its cards are numbered
// in order, a card that cannot be chosen offers no scope, one that can always
// offers This book, and a withheld scope is never also offered.
export const mapOwnerSearch = (
  value: OwnerSearchView,
  request: Pick<OwnerSearchRequest, 'provider' | 'lane'>,
): OwnerSearchView => {
  if (
    value.provider !== request.provider ||
    value.lane !== request.lane ||
    (value.marketplace !== null) !== (value.provider === 'audible_catalog') ||
    value.cards.some(
      (card, index) =>
        card.position !== index ||
        card.choosable !== card.scopes.includes('work') ||
        (!card.choosable && card.scopes.length > 0) ||
        card.withheld.some((withheld) => card.scopes.includes(withheld.scope)),
    )
  )
    throw new ApiError(502, 'contradictory_owner_search')
  return value
}
// The checks the identifiers file preview's schema cannot state (#1478): its
// counts add up to its rows, and each list holds exactly the rows it counts.
const mapIdentifierPreview = (value: IdentifierPreviewView): IdentifierPreviewView => {
  const counted = Object.values(value.counts).reduce((total, count) => total + count, 0)
  if (
    counted !== value.rows ||
    value.will_link.length !== value.counts.will_link ||
    value.refused.length !== value.rows - value.counts.will_link
  )
    throw new ApiError(502, 'contradictory_identifier_preview')
  return value
}
// Only an imported preview names its import and how many works it linked.
const mapIdentifierPreviewStatus = (
  value: IdentifierPreviewStatusView,
): IdentifierPreviewStatusView => {
  if ((value.state === 'imported') !== (value.import_id !== null && value.linked !== null))
    throw new ApiError(502, 'contradictory_identifier_preview')
  return value
}
// A withdraw answers a withdrawal; a choose answers a link or its replacement.
const mapOwnerLinkChange = (
  value: OwnerLinkChange,
  expected: 'withdraw' | 'link' | null,
): OwnerLinkChange => {
  if ((expected === 'withdraw') !== (value.action === 'withdraw'))
    throw new ApiError(502, 'contradictory_owner_link_change')
  return value
}

const mapChoiceContexts = (
  value: readonly ChoiceContextDto[],
  proposedValueCount: number,
): readonly ChoiceContextView[] => {
  const contexts = value.map((item) => ({
    alternativeId: item.alternative_id,
    evidence: item.evidence.map(({ source, language, observation, passage, role }) => ({
      source,
      language,
      observation,
      passage,
      role,
    })),
    limitations: item.limitations,
    rationale: item.rationale,
    recommendation: item.recommendation,
    recommendationReason: item.recommendation_reason,
    selection: item.selection,
    matchBasis: item.match_basis ?? null,
  }))
  const [current, ...proposed] = contexts
  // current-first and proposed-count; X55 (the current context names no
  // alternative), X56 (later ones are proposed and name one), X57 (distinct).
  if (
    current?.selection !== 'current' ||
    current.alternativeId !== null ||
    proposed.length < proposedValueCount ||
    proposed.some(
      (context) => context.selection !== 'proposed' || context.alternativeId === null,
    ) ||
    new Set(proposed.map((context) => context.alternativeId)).size !== proposed.length
  )
    throw new ApiError(502, 'misaligned_choice_contexts')
  return contexts
}

const mapCoverObservation = (
  value: CoverObservationDto | null,
  candidateReference: string,
  previewSha256: string,
): CoverObservationView | null => {
  if (value === null) return null
  if (value.candidate_reference !== candidateReference || value.preview_sha256 !== previewSha256)
    throw new ApiError(502, 'misaligned_cover_observation')
  return {
    candidateReference: value.candidate_reference,
    composition: value.composition,
    coverTextLanguage: value.cover_text_language,
    explicitImagery: value.explicit_imagery,
    formatBranding: value.format_branding,
    medium: value.medium,
    overlayMarking: value.overlay_marking,
    placeholder: value.placeholder,
    previewSha256: value.preview_sha256,
    previewVariant: value.preview_variant,
    promotionalText: value.promotional_text,
    reproduction: value.reproduction,
    seriesStyling: value.series_styling,
    thumbnailLegibility: value.thumbnail_legibility,
    tieInBranding: value.tie_in_branding,
  }
}

/**
 * The retained original as the owner's way back (#1363, D2): never the
 * current cover, never reviewed or ranked, and choosable exactly while the
 * server still offers it, which it does only while its copy is kept. One the
 * decoder refused has no size or preview at all (#1362).
 */
const mapRetainedCandidate = (
  candidate: CoverConsiderationDto['candidates'][number],
): CoverCandidateView => {
  const previewless = [
    candidate.height,
    candidate.width,
    candidate.preview_sha256,
    candidate.transport_sha256,
  ].filter((value) => value === null).length
  if (
    (previewless !== 0 && previewless !== 4) ||
    candidate.identity !== null ||
    candidate.incumbent ||
    candidate.match_state !== 'match_not_confirmed' ||
    candidate.match_reason !== null ||
    candidate.observation !== null ||
    candidate.deterministic_rank !== null ||
    candidate.deterministic_rank_key !== null ||
    candidate.manual_eligible !== candidate.selectable ||
    candidate.source_kinds.length !== 1 ||
    candidate.source_kinds[0] !== 'retained'
  )
    throw new ApiError(502, 'contradictory_retained_cover')
  return {
    artifactId: candidate.artifact_id,
    candidateKind: 'retained',
    deterministicCitations: candidate.deterministic_citations,
    deterministicRank: null,
    deterministicRankKey: null,
    height: candidate.height,
    identity: null,
    incumbent: false,
    matchState: 'match_not_confirmed',
    observation: null,
    originalSha256: candidate.original_sha256,
    ordinal: candidate.ordinal,
    previewSha256: candidate.preview_sha256,
    reference: candidate.reference,
    selectable: candidate.selectable,
    manualEligible: candidate.manual_eligible,
    sourceKinds: candidate.source_kinds,
    state: candidate.state,
    width: candidate.width,
  }
}

export const mapCoverConsideration = (value: CoverConsiderationDto): CoverConsiderationView => {
  const providerFetching = value.provider_fetching
  const ready = value.ready
  const candidates = value.candidates.map((candidate): CoverCandidateView => {
    if (candidate.candidate_kind === 'retained') return mapRetainedCandidate(candidate)
    const { identity, incumbent, selectable } = candidate
    if (identity === null) throw new ApiError(502, 'contradictory_cover_identity')
    const deterministicRank = candidate.deterministic_rank
    const deterministicRankKey = candidate.deterministic_rank_key
    // X52: the rank key's first six items are integers and the last is the
    // candidate's reference.
    if (
      deterministicRankKey !== null &&
      (!deterministicRankKey.slice(0, 6).every((item) => Number.isInteger(item)) ||
        deterministicRankKey[6] !== candidate.reference)
    )
      throw new ApiError(502, 'invalid_cover_deterministic_rank_key')
    const expectedMatchState =
      identity.outcome === 'verified_manifestation_match'
        ? 'same_edition'
        : identity.outcome === 'verified_work_match'
          ? 'same_book'
          : 'match_not_confirmed'
    const confirmed = expectedMatchState !== 'match_not_confirmed'
    // Why a proposed cover contradicts the book (#1790); the incumbent never
    // carries one.
    const contradiction = incumbent
      ? undefined
      : identity.outcome === 'conflict'
        ? identity.reasons.includes('manifestation_publication_incompatible')
          ? 'edition'
          : 'book'
        : identity.reasons.includes('retained_creator_or_contributor_disagreement')
          ? 'creator'
          : undefined
    const manualEligible = candidate.manual_eligible
    if (manualEligible !== (!incumbent && contradiction === undefined))
      throw new ApiError(502, 'contradictory_cover_manual_eligibility')
    const { reference, height, width } = candidate
    const previewSha256 = candidate.preview_sha256
    // Only a retained original may have no preview (#1362).
    if (
      height === null ||
      width === null ||
      previewSha256 === null ||
      candidate.transport_sha256 === null
    )
      throw new ApiError(502, 'missing_cover_preview')
    const observation = mapCoverObservation(candidate.observation, reference, previewSha256)
    const matchState = candidate.match_state
    // match-state and unconfirmed-unranked; X59 (a confirmed incumbent is
    // unselectable and unranked with a key; a confirmed alternative has a key).
    if (
      matchState !== expectedMatchState ||
      (!confirmed && (selectable || deterministicRank !== null || deterministicRankKey !== null)) ||
      (confirmed &&
        incumbent &&
        (selectable || deterministicRank !== null || deterministicRankKey === null)) ||
      (confirmed && !incumbent && deterministicRankKey === null)
    )
      throw new ApiError(502, 'contradictory_cover_identity')
    // match-reason. Display only: the identity, selection and rank checks
    // above are unchanged.
    const matchReason = candidate.match_reason
    if (matchReason !== null && (incumbent || identity.outcome === 'conflict'))
      throw new ApiError(502, 'contradictory_cover_match_reason')
    // A larger copy is never the current cover and always confirmed (#1363).
    if (candidate.candidate_kind === 'larger_copy' && (incumbent || !confirmed))
      throw new ApiError(502, 'contradictory_cover_identity')
    return {
      artifactId: candidate.artifact_id,
      candidateKind: candidate.candidate_kind,
      ...(contradiction === undefined ? {} : { contradiction }),
      deterministicCitations: candidate.deterministic_citations,
      deterministicRank,
      deterministicRankKey,
      height,
      identity,
      incumbent,
      matchState,
      ...(matchReason === null ? {} : { matchReason }),
      observation,
      originalSha256: candidate.original_sha256,
      ordinal: candidate.ordinal,
      previewSha256,
      reference,
      selectable,
      manualEligible,
      sourceKinds: candidate.source_kinds,
      state: candidate.state,
      width,
    }
  })
  // unique-references, X58 (distinct artifacts) and ordinal-position, which
  // also leaves no ordinal repeated.
  if (
    new Set(candidates.map((candidate) => candidate.reference)).size !== candidates.length ||
    new Set(candidates.map((candidate) => candidate.artifactId)).size !== candidates.length ||
    candidates.some((candidate, index) => candidate.ordinal !== index)
  )
    throw new ApiError(502, 'misaligned_cover_candidates')
  const incumbentState = value.incumbent.state
  const incumbents = candidates.filter((candidate) => candidate.incumbent)
  // Two incumbents fail both states: an absent or unavailable one admits none,
  // an available one exactly one.
  if (
    ((incumbentState === 'absent' || incumbentState === 'unavailable') &&
      (incumbents.length !== 0 || value.incumbent.reference !== null)) ||
    (incumbentState === 'available' &&
      (incumbents.length !== 1 || value.incumbent.reference !== incumbents[0]?.reference))
  )
    throw new ApiError(502, 'misaligned_cover_incumbent')
  const proposedReferences = candidates
    .filter((candidate) => candidate.manualEligible && !candidate.incumbent)
    .map((candidate) => candidate.reference)
  const choiceContexts = mapChoiceContexts(value.choice_contexts, proposedReferences.length)
  // X60: proposed contexts follow the eligible alternatives in order.
  if (
    choiceContexts
      .slice(1)
      .some((context, index) => context.alternativeId !== proposedReferences[index])
  )
    throw new ApiError(502, 'misaligned_cover_choice_contexts')
  const { policy } = value
  // A policy judges the reviewed covers; the retained original is never
  // reviewed, so it may be the only candidate beside no policy (#1363).
  if ((policy === null) !== candidates.every((candidate) => candidate.candidateKind === 'retained'))
    throw new ApiError(502, 'invalid_cover_policy_candidates')
  const policyStatus = policy === null ? null : policy.status
  const policyOwnerReady = policy === null ? false : policy.owner_ready
  const reviewerStatus = value.reviewer_status
  const reviewerUnavailableReason = value.reviewer_unavailable_reason
  // X61: an unavailable reason needs the unavailable status.
  if (reviewerUnavailableReason !== null && reviewerStatus !== 'unavailable')
    throw new ApiError(502, 'invalid_cover_reviewer_unavailable_reason')
  // A reviewer failure code needs the failed status, or the unavailable one
  // for a question not sent while its service was out of credit (#2279) or
  // at the cover daily limit (#2773), the monthly limit or a pause for
  // unconfirmed charges (ADR-0120), which is never a failed one.
  const reviewerFailureCode = value.reviewer_failure_code
  if (
    reviewerFailureCode !== null &&
    (reviewerFailureCode === 'daily_limit' ||
    reviewerFailureCode === 'spending_limit' ||
    reviewerFailureCode === 'spending_held' ||
    reviewerFailureCode === 'unconfirmed_charges'
      ? reviewerStatus !== 'unavailable'
      : reviewerStatus !== 'failed' &&
        !(
          reviewerStatus === 'unavailable' &&
          (reviewerFailureCode === 'quota_exhausted' ||
            reviewerFailureCode === 'spend_limit_reached')
        ))
  )
    throw new ApiError(502, 'invalid_cover_reviewer_failure_code')
  const recommendedReference = policy === null ? null : policy.recommended_candidate_reference
  const acceptable = policy === null ? [] : policy.acceptable_candidate_references
  if ((policyStatus === 'recommended') !== (recommendedReference !== null))
    throw new ApiError(502, 'contradictory_cover_policy')
  const byReference = new Map(candidates.map((candidate) => [candidate.reference, candidate]))
  const rankedAlternatives = candidates
    .filter((candidate) => candidate.deterministicRank !== null && !candidate.incumbent)
    .sort((left, right) => (left.deterministicRank ?? 0) - (right.deterministicRank ?? 0))
  const rankedReferences = rankedAlternatives.map((candidate) => candidate.reference)
  if (
    acceptable.some(
      (reference) =>
        !byReference.has(reference) || byReference.get(reference)?.deterministicRank === null,
    ) ||
    rankedAlternatives.some((candidate, index) => candidate.deterministicRank !== index + 1) ||
    (acceptable.length === 0
      ? !providerFetching && rankedReferences.length !== 0
      : acceptable.length !== rankedReferences.length ||
        acceptable.some((reference, index) => reference !== rankedReferences[index])) ||
    (recommendedReference !== null &&
      (!acceptable.includes(recommendedReference) ||
        byReference.get(recommendedReference)?.selectable !== true ||
        byReference.get(recommendedReference)?.incumbent === true))
  )
    throw new ApiError(502, 'contradictory_cover_policy')
  if (
    candidates.some(
      (candidate) =>
        candidate.state !==
        (!candidate.selectable
          ? 'excluded'
          : candidate.reference === recommendedReference
            ? 'recommended'
            : acceptable.includes(candidate.reference)
              ? 'acceptable'
              : 'available'),
    )
  )
    throw new ApiError(502, 'contradictory_cover_candidate_state')
  const recommendedContexts = choiceContexts.filter(
    (context) => context.recommendation === 'recommended',
  )
  const currentReference = candidates.find((candidate) => candidate.incumbent)?.reference ?? null
  const expectedReference = recommendedReference
  const expectedContext =
    expectedReference === null
      ? undefined
      : expectedReference === currentReference
        ? choiceContexts[0]
        : choiceContexts.slice(1).find((context) => context.alternativeId === expectedReference)
  if (
    (expectedContext === undefined && recommendedContexts.length !== 0) ||
    (expectedContext !== undefined &&
      (recommendedContexts.length !== 1 || recommendedContexts[0] !== expectedContext)) ||
    candidates.some(
      (candidate) => candidate.state === 'recommended' && candidate.reference !== expectedReference,
    ) ||
    (expectedReference !== null &&
      candidates.find((candidate) => candidate.reference === expectedReference)?.state !==
        'recommended')
  )
    throw new ApiError(502, 'contradictory_cover_recommendation')
  if (
    ready !==
      (!providerFetching &&
        candidates.some((candidate) => candidate.incumbent || candidate.manualEligible)) ||
    candidates.some(
      (candidate) =>
        candidate.matchState !== 'match_not_confirmed' &&
        !candidate.incumbent &&
        candidate.selectable !== policyOwnerReady,
    ) ||
    (providerFetching === ready && acceptable.length > 0) ||
    candidates.some(
      (candidate) =>
        (candidate.deterministicRank === null) !== !acceptable.includes(candidate.reference),
    ) ||
    acceptable.some(
      (reference, index) => byReference.get(reference)?.deterministicRank !== index + 1,
    )
  )
    throw new ApiError(502, 'contradictory_cover_readiness')
  return {
    id: value.consideration_id,
    current: value.current,
    candidates,
    choiceContexts,
    incumbent: { reference: value.incumbent.reference, state: incumbentState },
    omissions: value.omissions,
    policy,
    stage:
      policy === null
        ? null
        : {
            language: policy.stage.language,
            outcome: policy.stage.outcome,
            reason: policy.stage.reason,
          },
    providerFetching,
    ready,
    policyPreferences: {
      avoidPromotionalText: value.policy_preferences.avoid_promotional_text,
      avoidTieInBranding: value.policy_preferences.avoid_tie_in_branding,
      preferMinimalComposition: value.policy_preferences.prefer_minimal_composition,
    },
    policyReference: value.policy_reference,
    reviewerEngine: value.reviewer_engine,
    reviewerModel: value.reviewer_model,
    reviewerAccessRevision: value.reviewer_access_revision,
    reviewerStatus,
    reviewerUnavailableReason,
    ...(reviewerFailureCode === null ? {} : { reviewerFailureCode }),
    ...(value.supersedes_id === null ? {} : { supersedesId: value.supersedes_id }),
    targetFingerprint: value.target_fingerprint,
  }
}

// Read on a clone so a non-`csrf` 403 still reaches the ordinary error path.
const challengeCode = async (response: Response) => (await structuredError(response.clone())).code

const structuredError = async (response: Response) => {
  let value: unknown
  try {
    value = await response.json()
  } catch {
    return new ApiError(response.status, 'invalid_error_response')
  }
  if (!record(value) || !record(value.error) || typeof value.error.code !== 'string')
    return new ApiError(response.status, 'invalid_error_response')
  return new ApiError(
    response.status,
    value.error.code,
    typeof value.error.reason === 'string' ? value.error.reason : null,
    typeof value.error.retry_at === 'number' && Number.isInteger(value.error.retry_at)
      ? value.error.retry_at
      : null,
    typeof value.error.kind === 'string' ? value.error.kind : null,
  )
}
