import { coverHeldCopy, coverSpendingCopy } from './reviewerSpending'
import type {
  AudioSurface,
  ClaimBasis,
  ClaimKind,
  CoverHistoryOutcome,
  CoverReviewerFailureCode,
  CoverSourceKind,
  DescriptionState,
  EvidenceRole,
  FieldState,
  FileHealthKind,
  FileHealthWork,
  MediaHealthKind,
  MediaKind,
  ModelFamily,
  PreparationFailureStage,
  PreparationFailureStatus,
  ProviderQueryKind,
  ProviderStatus,
  ReviewerState,
  ReviewerTask,
  ScanState,
  SettingsView,
  SidecarSetAsideView,
  PreviewDisposition,
  SuspensionReason,
  TargetDestination,
  TransitionOutcome,
} from './api/http'
import { TARGET_DESTINATIONS } from './api/http'

// Every code an owner surface names has an entry here, in a map that
// `satisfies` a Record over the code's closed set, so a code without owner
// words fails the type check. There is no sentence-case fallback: a code read
// as its own label is how `Isbn`, `PublishedYear` and `Asin` reached the owner
// (#1286). Two families are open on the wire rather than closed, and say so
// where they are named: cover policy notes and Activity's ledger states each
// keep one neutral sentence for a code this build does not know.

// One name per field, in Library, review, Activity and Policy alike.
export const destinationLabels = {
  title: 'Title',
  subtitle: 'Subtitle',
  authors: 'Authors',
  narrators: 'Narrators',
  series: 'Series',
  genres: 'Genres',
  publishedYear: 'Publication year',
  publishedDate: 'Publication date',
  publisher: 'Publisher',
  description: 'Description',
  isbn: 'ISBN',
  asin: 'ASIN',
  language: 'Language',
  explicit: 'Explicit content',
  tags: 'Tags',
  cover: 'Cover',
} satisfies Record<TargetDestination, string>
export const destinationLabel = (destination: TargetDestination) => destinationLabels[destination]
// A label inside a sentence: `Which ISBN should this work use?`, `3
// publication date changes`. An acronym keeps its capitals.
export const inSentence = (label: string) =>
  /^[A-Z]{2,}$/u.test(label) ? label : label.toLowerCase()
export const destinationPhrase = (destination: TargetDestination) =>
  inSentence(destinationLabels[destination])
// Whom a write hold stops: one field, or every field of a connection, which
// is stored with no destination (#2188).
export const writeHoldSubject = (destination: string | null) => {
  const field = TARGET_DESTINATIONS.find((candidate) => candidate === destination)
  return field === undefined ? 'Writes' : `Writes to the ${destinationPhrase(field)}`
}
// Fields named in the plural take a plural verb: `The authors were empty`.
const pluralDestinations: ReadonlySet<TargetDestination> = new Set([
  'authors',
  'narrators',
  'genres',
  'tags',
])
export const destinationIsPlural = (destination: TargetDestination) =>
  pluralDestinations.has(destination)
// An owner's clear, said the same way where it was recorded and in History.
export const clearedSentence = (destination: TargetDestination, already = false) =>
  `You ${already ? 'already ' : ''}cleared the ${destinationPhrase(destination)}.`
// The values of a list in one phrase: `Drama`, `Drama and Fantasy`,
// `A, B, and C`.
export const listPhrase = (values: readonly string[]) =>
  new Intl.ListFormat('en', { type: 'conjunction' }).format(values)
// Book matching's levels in the owner's words. Library → Duplicates offers the
// two title levels by the same words (#1342).
export const workIdentityLabels = {
  identifier: 'Confirmed matches only',
  title_and_creator_exact: 'Same title and every author',
  title_and_creator: 'Same title and any author',
} as const satisfies Record<SettingsView['document']['matching']['work_identity'], string>
// Names entered, said by their count in History, which lists them below.
export const namesEnteredSentence = (count: number) =>
  `You entered ${String(count)} ${count === 1 ? 'name' : 'names'}.`

// The comparison conditions a review names beside a field. This map is the
// whole set: a notice outside it is not a comparison condition and is never
// shown as one.
const materialReasonLabels = {
  isbn_creator_supported_title: 'The ISBN and author support this title',
  isbn_title_material_conflict:
    'The sources disagree about the work or title. Choose the title yourself',
  bibliographic_combination_unresolved:
    'The sources do not settle one combination of these details. Choose them yourself',
  competing_evidence: 'The sources disagree. Choose the value yourself',
  date_refinement_requires_corroboration:
    'A more exact date needs a second source before it can replace this one',
  date_year_conflict: 'The sources disagree about the year',
  language_display_name:
    'The current value names the same language. Accepting only changes how it is written',
  language_sources_contradict_current:
    'At least two sources name this language, and none names the current one',
  field_policy_conflict:
    'Your policy for this field and the sources point different ways. Choose the value yourself',
  insufficient_independent_corroboration: 'Not enough independent sources agree on this value',
  no_safe_bibliographic_combination: 'No combination of these details can be chosen for you',
  populated_subjective_field: 'This field already has a value of yours, so a change needs you',
  provider_consensus_title_bracket_source_tag:
    'Independent sources agree once the tag in square brackets is removed',
  provider_consensus_title_explicit_identifier:
    'Independent sources agree once the labelled ISBN is removed',
  provider_consensus_title_parenthesized_bare_number:
    'Independent sources agree once the number in brackets is removed',
  provider_consensus_title_parenthesized_series_name:
    'Independent sources agree once the series name in brackets is kept as the series',
  provider_consensus_title_parenthesized_year:
    'Independent sources agree once the year in brackets is removed',
  provider_consensus_title_subtitle_segment:
    'Independent sources agree once the part after the colon is kept as the subtitle',
  provider_consensus_title_colon_unused:
    'Only this work’s own details give the part after the colon as a subtitle. Choose the title yourself',
  provider_consensus_title_series_unpreserved:
    'No source gives the series name in brackets as the series',
  decoration_equivalent_bracket_source_tag:
    'Sources agree once the tag in square brackets is removed. The current title is kept',
  decoration_equivalent_explicit_identifier:
    'Sources agree once the labelled ISBN is removed. The current title is kept',
  decoration_equivalent_parenthesized_bare_number:
    'Sources agree once the number in brackets is removed. The current title is kept',
  decoration_equivalent_parenthesized_series_name:
    'Sources agree once the series name in brackets is removed. The current title is kept',
  decoration_equivalent_parenthesized_year:
    'Sources agree once the year in brackets is removed. The current title is kept',
  decoration_equivalent_subtitle_segment:
    'Sources agree once the part after the colon is removed. The current title is kept',
  decoration_tidy_bracket_source_tag:
    'Sources agree once the tag in square brackets is removed. The current title is tidied to match',
  decoration_tidy_explicit_identifier:
    'Sources agree once the labelled ISBN is removed. The current title is tidied to match',
  decoration_tidy_parenthesized_bare_number:
    'Sources agree once the number in brackets is removed. The current title is tidied to match',
  decoration_tidy_parenthesized_series_name:
    'Sources agree once the series name in brackets is kept as the series. The current title is tidied to match',
  decoration_tidy_parenthesized_year:
    'Sources agree once the year in brackets is removed. The current title is tidied to match',
  decoration_tidy_subtitle_segment:
    'Sources agree once the part after the colon is removed. The current title is tidied to match',
  decoration_tidy_series_unpreserved:
    'No source gives the series name in brackets as the series. Choose the title yourself',
  decoration_equivalence_provider_dissent:
    'Another source gives a different work title. Choose the title yourself',
  decoration_equivalence_decorated_consensus:
    'More sources give the title with the extra text than without it. Choose the title yourself',
  subtitle_segment_uncorroborated: 'No other source gives the part after the colon as a subtitle',
  subtitle_segment_provider_dissent:
    'Another source gives a different subtitle. Choose the subtitle yourself',
  subtitle_segment_decorated_consensus:
    'The part after the colon reads as part of the title: no source has it, or at least as many sources include it as leave it out',
  provider_consensus_contributor_display: 'Independent sources agree on how the names are written',
  sources_agree_title: 'Independent sources agree on this title and no source gives another',
  current_title_most_stated:
    'Sources give the current title more often than any other, or other titles only add extra text to it. The current title is kept',
  file_title_replaced:
    'Sources give the current title more often than any other, or other titles only add extra text to it. The current title is kept',
  title_edition_named: 'The extra text names an edition. Choose the title yourself',
  title_is_series_name:
    'Without the extra text, the title would be only the series name. Choose the title yourself',
  decoration_tidy_added_text:
    'Two or more sources give this title without the added text. The current title is tidied to match',
  decoration_tidy_order_inverted_series_prefix:
    'Sources agree once the series text in front of the title is removed. The current title is tidied to match',
  decoration_tidy_leading_sequence_token:
    'Sources agree once the number in front of the title is removed. The current title is tidied to match',
  decoration_tidy_series_segment:
    'Sources agree once the series name after the colon is removed. The current title is tidied to match',
  decoration_tidy_sales_blurb_segment:
    'Sources agree once the sales text after the colon is removed. The current title is tidied to match',
  decoration_tidy_generic_tail:
    'Sources agree once an ending such as “A Novel” is removed. The current title is tidied to match',
  contributor_names_written_alike:
    'Sources give the current names more often than any others, or write the same names differently. The current names are kept',
  contributor_name_turned_round:
    'A name written surname first is turned round to match how a source writes it',
}
export type MaterialComparisonReason = keyof typeof materialReasonLabels
export const materialReasonLabel = (code: string) =>
  Object.hasOwn(materialReasonLabels, code)
    ? materialReasonLabels[code as MaterialComparisonReason]
    : undefined
export const materialComparisonReasons = Object.keys(
  materialReasonLabels,
) as readonly MaterialComparisonReason[]
// The conditions whose words ask the owner to choose. An optional choice
// already says there is nothing to decide, so these are left off it; every other
// condition still explains the choice (#1450, #1557).
export const choiceRequestReasons: ReadonlySet<string> = new Set<MaterialComparisonReason>([
  'isbn_title_material_conflict',
  'bibliographic_combination_unresolved',
  'competing_evidence',
  'field_policy_conflict',
  'populated_subjective_field',
  'provider_consensus_title_colon_unused',
  'decoration_tidy_series_unpreserved',
  'title_edition_named',
  'title_is_series_name',
  'decoration_equivalence_provider_dissent',
  'decoration_equivalence_decorated_consensus',
  'subtitle_segment_provider_dissent',
])

// A report's file format, as the owner calls the item.
export const mediaKindLabels = {
  epub: 'Ebook (EPUB)',
  azw3: 'Ebook (AZW3)',
  mobi: 'Ebook (MOBI)',
  m4b: 'Audiobook (M4B)',
  m4a: 'Audiobook (M4A)',
  mp3: 'Audiobook (MP3)',
  audio: 'Audiobook',
  unknown: 'Format not recorded',
} satisfies Record<MediaKind, string>

export const mediaHealthLabels = {
  runtime_short_of_provider: 'Shorter than the edition',
  runtime_short_of_every_edition: 'Shorter than every edition',
  runtime_longer_than_every_edition: 'Longer than every edition',
  chapter_structure_mismatch: 'Chapters differ from the edition',
  chapters_absent: 'Not divided into chapters',
  chapter_titles_positional: 'Chapters told apart only by position',
  track_sequence_gap: 'A track is missing from the sequence',
  track_sequence_disorder: 'Tracks are out of order',
  track_duration_unavailable: 'A track has no readable length',
  chapter_atoms_partial: 'Chapter markers are incomplete',
  tag_disagrees_across_tracks: 'Tracks carry different tags',
  asin_disagrees_across_tracks: 'Tracks carry different ASINs',
  container_unexpected: 'Unexpected file container',
  codec_unexpected: 'Unexpected audio format',
  duration_unstated: 'Running time not stated',
  stream_encrypted: 'Audio is encrypted',
  media_unreadable: 'Audio could not be read',
} satisfies Record<MediaHealthKind, string>

export const lookupLabels = {
  isbn: 'ISBN lookup',
  work: 'Title and author lookup',
  asin: 'ASIN lookup',
  discovery: 'Search',
  none: 'No lookup',
  link: 'Linked record',
  record: 'Earlier matched record',
} satisfies Record<ProviderQueryKind, string>

// The ISBN lane an audiobook's companion EPUB planned (#1723). An audiobook
// states no ISBN of its own, so its row says where the ISBN came from, for
// every status.
export const companionIsbnLookupLabel = 'ISBN lookup (EPUB in this folder)'

// The title and author lane a book link anchors searches with the linked
// record's own title and authors (#1477).
export const anchoredLookupLabel = 'Search with the linked record'

export const sourceLookupLabel = (source: {
  laneKind: ProviderQueryKind
  companionIsbn: boolean
  anchored: boolean
}): string =>
  source.companionIsbn
    ? companionIsbnLookupLabel
    : source.anchored && source.laneKind === 'work'
      ? anchoredLookupLabel
      : lookupLabels[source.laneKind]

// The server's closed lane status is an audit token, not something an owner can
// read: `candidates` and `candidate_limit_exceeded` differ by one word and mean
// opposite things. The consequence beside it is the server's own owner-facing
// sentence; this names the outcome the owner is looking for.
export const sourceStatusLabels = {
  candidates: 'Matches found',
  no_match: 'No match',
  disabled: 'Turned off',
  insufficient_input: 'Too little to search with',
  authentication: 'API key refused',
  authorization: 'Access denied',
  rate_limited: 'Limiting requests',
  unavailable: 'Unavailable',
  incomplete: 'Incomplete answer',
  malformed: 'Unreadable answer',
  oversized: 'Answer too large',
  candidate_limit_exceeded: 'Too many matches',
  query_limit_exceeded: 'Lookup limit reached',
  not_needed: 'Not needed',
  adapter_fault: 'Failed in Mechanical Librarian',
} satisfies Record<ProviderStatus, string>

// A cover-only lane asked for an audiobook's cover alone, so what it found is
// a cover, never a match (#1779). Its failures keep their own labels.
export const sourceStatusLabel = (source: {
  status: ProviderStatus
  coverOnly: boolean
}): string =>
  source.coverOnly && source.status === 'candidates'
    ? 'Cover found'
    : sourceStatusLabels[source.status]

export const claimKindLabels = {
  title: 'Title',
  subtitle: 'Subtitle',
  creator: 'Author',
  contributor: 'Contributor',
  series: 'Series',
  series_sequence: 'Series position',
  isbn: 'ISBN',
  asin: 'ASIN',
  publication_date: 'Publication date',
  date_event: 'Dated event',
  contextual_credit: 'Other credit',
  publisher: 'Publisher',
  description: 'Description',
  language: 'Language',
  subject: 'Subject',
  imprint: 'Imprint',
  genre: 'Genre',
  tag: 'Tag',
  duration: 'Running time',
  performance_type: 'Performance',
  adult_product: 'Adult content',
} satisfies Record<ClaimKind, string>

// Why Media health says files beside the audio were set aside (#1795), for one
// file and for several. Another edition's file loses `_EDITION_FIELDS` in
// `audio_sidecar_association.py`; a sidecar's contributors are its narrators.
const sidecarSetAsideSentences = {
  target_record: [
    'Not used because Audiobookshelf writes it from its own record of this audiobook.',
    'Not used because Audiobookshelf writes them from its own record of this audiobook.',
  ],
  shared_folder: [
    'Not used because Audiobookshelf does not list every audio or ebook file in this folder as part of this audiobook.',
    'Not used because Audiobookshelf does not list every audio or ebook file in this folder as part of this audiobook.',
  ],
  other_file: [
    'Not used because the file name this CUE sheet gives does not match an audio file in this audiobook.',
    'Not used because the file name each CUE sheet gives does not match an audio file in this audiobook.',
  ],
  other_book: [
    'Not used because it does not give both this audiobook’s title and one of its authors or narrators.',
    'Not used because none of them gives both this audiobook’s title and one of its authors or narrators.',
  ],
  initials_spelling: [
    'Not used because its authors or narrators differ from this audiobook’s only in how initials are spaced or dotted.',
    'Not used because their authors or narrators differ from this audiobook’s only in how initials are spaced or dotted.',
  ],
  collection: [
    'Not used because it describes a collection that includes this audiobook.',
    'Not used because each describes a collection that includes this audiobook.',
  ],
  other_edition: [
    'Its ASIN is not in the audio files’ tags, so its ASIN, narrators, performance and language were not used.',
    'Their ASINs are not in the audio files’ tags, so their ASINs, narrators, performance and language were not used.',
  ],
} satisfies Record<
  Exclude<SidecarSetAsideView['code'], 'sidecars_disagree'>,
  readonly [string, string]
>
export const sidecarSetAsideSentence = (entry: SidecarSetAsideView, count: number) => {
  if (entry.code !== 'sidecars_disagree')
    return sidecarSetAsideSentences[entry.code][count > 1 ? 1 : 0]
  const field =
    entry.field === 'contributor' ? 'narrators' : inSentence(claimKindLabels[entry.field])
  return count > 2
    ? `These files disagree on the ${field}, so no file’s value was used.`
    : `The two files disagree on the ${field}, so neither file’s value was used.`
}

// A recorded performance claim's canonical value, as the screen says it (#2073).
// Anything outside this vocabulary keeps its recorded text.
const performanceTypeLabels = {
  unabridged: 'Unabridged',
  abridged: 'Abridged',
  dramatized: 'Dramatised',
  full_cast: 'Full cast',
} satisfies Record<string, string>

export const performanceTypeLabel = (value: string): string =>
  Object.hasOwn(performanceTypeLabels, value)
    ? performanceTypeLabels[value as keyof typeof performanceTypeLabels]
    : value

export const claimBasisLabels = {
  opening_matter: 'Opening pages',
  package_metadata: 'EPUB metadata',
  target_metadata: 'Audiobookshelf record',
  embedded_tag: 'Audio file tags',
  sidecar: 'Sidecar file',
  path: 'Folder and file name',
  prior_admission: 'Earlier matched edition',
  kindle_header: 'Kindle file metadata',
} satisfies Record<ClaimBasis, string>

export const fieldStateLabels = {
  valid: 'Valid',
  absent: 'Not present',
  malformed: 'Unreadable',
  oversized: 'Too long to use',
  unsupported: 'Not supported',
  untyped: 'Unrecognised form',
  inapplicable: 'Does not apply',
} satisfies Record<FieldState, string>

// Where embedded cover art was found, inside `Embedded cover art is present (…)`.
export const audioSurfaceLabels = {
  container_format: 'container metadata',
  container_stream: 'an embedded image',
  mp4_ilst: 'MP4 tags',
  mp4_freeform: 'MP4 custom tags',
  mp4_freeform_tone: 'MP4 custom tags',
  id3_frame: 'ID3 tags',
  id3_user_text: 'ID3 custom tags',
  sidecar_libation: 'Libation sidecar file',
  sidecar_opf: 'OPF sidecar file',
  sidecar_nfo: 'NFO sidecar file',
  sidecar_cue: 'CUE sheet',
  path_folder: 'folder name',
  path_file: 'file name',
} satisfies Record<AudioSurface, string>

export const preparationStatusLabels = {
  provider: 'A source failed',
  configuration: 'A source’s settings need a change',
  authentication: 'A source refused its API key',
  stale: 'The work changed during preparation',
  transient: 'Retries ran out',
  projection: 'The review could not be prepared',
  failed: 'Preparation failed',
  currentness: 'The source changed during preparation',
  persistence: 'Progress could not be saved',
  unsupported_media: 'Unsupported media',
  unreadable_media: 'Unreadable media',
  parser_refused: 'Media too complex to read',
  multi_file_budget_exceeded: 'Audiobook too large to read',
  multi_file_time_exceeded: 'Audiobook took too long to read',
  missing_required_input: 'Required input missing',
  malformed_retained_data: 'Saved preparation data unreadable',
  internal_failure: 'Preparation stopped',
  item_no_media: 'No file in Audiobookshelf',
  item_unreadable: 'Details unreadable',
  item_oversized: 'Details too large',
  unknown: 'Preparation failed',
} satisfies Record<PreparationFailureStatus, string>
// Why the catalogue leaves a work unprepared, and every kind File health lists
// (#1343). The other two groups keep the words they have elsewhere.
type Excluded = NonNullable<FileHealthWork['excluded']>
export const excludedLabels = {
  format_not_prepared: 'Format not read',
  files_not_located: 'File paths disagree',
  ebook_shape_not_prepared: 'No single ebook file',
  several_ebook_files: 'Several ebook files in one work',
  title_unreadable: 'Title unreadable',
} satisfies Record<Excluded['reason'], string>
export const fileHealthLabels = {
  ...mediaHealthLabels,
  ebook_encrypted: 'Protected by DRM',
  unsupported_media: preparationStatusLabels.unsupported_media,
  unreadable_media: preparationStatusLabels.unreadable_media,
  parser_refused: preparationStatusLabels.parser_refused,
  multi_file_budget_exceeded: preparationStatusLabels.multi_file_budget_exceeded,
  item_no_media: preparationStatusLabels.item_no_media,
  ...excludedLabels,
} satisfies Record<FileHealthKind, string>
export const isFileHealthKind = (value: unknown): value is FileHealthKind =>
  typeof value === 'string' && Object.hasOwn(fileHealthLabels, value)
/** An ebook prepared from its header, whose text is protected (#2845). */
export const ebookEncryptedGuidance = {
  reason: 'This ebook is protected by DRM. Its title and other details can still be read.',
  recovery: 'Replace it with an edition sold without DRM, then scan this library again.',
}
/** Why an unprepared work is left out, and what the owner can do about it. */
export const excludedGuidance = ({
  reason,
  format,
  audiobook,
}: Excluded): { reason: string; recovery: string } => {
  switch (reason) {
    case 'format_not_prepared':
      return audiobook
        ? {
            reason:
              'At least one of this audiobook’s audio files is in a format Mechanical Librarian does not read.',
            recovery: 'Use only M4B, M4A or MP3 files for it, then scan this library again.',
          }
        : {
            reason: format
              ? `This ebook is in ${format.toUpperCase()} format, which Mechanical Librarian does not read.`
              : 'This ebook is in a format Mechanical Librarian does not read.',
            recovery: 'Replace it with an EPUB, AZW3 or MOBI file, then scan this library again.',
          }
    case 'files_not_located':
      return {
        reason:
          'Mechanical Librarian could not tell where this work’s files are from the paths Audiobookshelf reports.',
        recovery:
          'Check the library’s media mount in Settings → Libraries and this work’s files in Audiobookshelf, then scan this library again.',
      }
    case 'ebook_shape_not_prepared':
      return {
        reason: 'Audiobookshelf does not name one ebook file for this work.',
        recovery: 'Check this work in Audiobookshelf, then scan this library again.',
      }
    case 'several_ebook_files': {
      const kind = format?.toUpperCase()
      return {
        reason: kind
          ? `Audiobookshelf holds more than one ${kind} file in this work, so Mechanical Librarian can’t tell whether it is one book. The work is not in Works, and nothing is decided or written for it, until it has one ${kind} file.`
          : 'Audiobookshelf holds more than one ebook file of the same format in this work, so Mechanical Librarian can’t tell whether it is one book. The work is not in Works, and nothing is decided or written for it, until it has one.',
        recovery:
          'Give each book a folder of its own and leave no book file beside those folders. Then rescan the library in Audiobookshelf, and scan this library again. The work stays with its old folder, so check its book link and pins if a different book is left there.',
      }
    }
    case 'title_unreadable':
      return {
        reason:
          'This work’s title in Audiobookshelf is empty, too long, starts or ends with a space, or holds control characters.',
        recovery: 'Correct the title in Audiobookshelf, then scan this library again.',
      }
  }
}
// Nothing was read for these, so no stage phrase follows their label (#2013).
export const unreadItemStatuses: ReadonlySet<PreparationFailureStatus> = new Set([
  'item_no_media',
  'item_unreadable',
  'item_oversized',
])
// These labels say what stopped on their own, so no stage phrase follows them.
// An audiobook too large or too slow to read is stopped as a whole, not by one stage.
export const standaloneLabelStatuses: ReadonlySet<PreparationFailureStatus> = new Set([
  ...unreadItemStatuses,
  'multi_file_budget_exceeded',
  'multi_file_time_exceeded',
])
export const preparationStageLabels = {
  extraction: 'while reading the file',
  provider: 'while searching sources',
  proposal: 'while comparing evidence',
  admission: 'while checking the proposal',
  projection: 'while preparing the review',
  complete: 'after preparation finished',
} satisfies Record<PreparationFailureStage, string>

// Why writes are held, as a clause: `Excluded — the connection lacks
// permission for it`, `Writes to the cover are held because …`.
export const writeHoldReasons = {
  connection_unavailable: 'the library connection needs checking',
  insufficient_permission: 'the connection lacks permission for it',
  field_unavailable: 'the library does not expose it',
  // The hold lifts after an hour, then longer after each repeat, up to a
  // day (#2188).
  unexpected_effect_behavior:
    'an earlier write behaved unexpectedly, so the field waits before trying again',
} satisfies Record<SuspensionReason, string>

export const scanStateLabels = {
  idle: 'Not scanned yet',
  queued: 'Waiting to start',
  discovering: 'Finding works',
  processing: 'Preparing works',
  completed: 'Complete',
  completed_with_failures: 'Complete · some works could not finish',
} satisfies Record<ScanState, string>

// A recorded write's lifecycle, read the same way in Activity and History.
export const writeStateLabels = {
  requested: 'Requested',
  running: 'Running',
  succeeded: 'Succeeded',
  failed: 'Failed',
  interrupted: 'Interrupted',
  planned: 'Planned',
  claimed: 'Preparing',
  applying: 'Writing',
  reconciling: 'Checking',
  retryable: 'Waiting to retry',
  verified: 'Written and checked',
  // A guarded write that closed for one of several reasons; Activity names the
  // reason beside it, work history does not yet. "stale" is the store's word,
  // not the owner's (#1542).
  stale: 'Closed',
  superseded: 'Replaced',
  abandoned: 'Stopped',
  no_change_required: 'No change needed',
} satisfies Record<DescriptionState, string>

export const previewDispositionLabels = {
  abstention: 'No automatic choice',
  candidate: 'Automatic choice',
  conflict: 'Sources disagree',
  ignore: 'Ignored by policy',
  keep_current: 'Keep current',
  manual: 'Needs you',
  unsupported: 'Not supported',
} satisfies Record<PreviewDisposition, string>

export const transitionLabels = {
  admitted: 'Entered review',
  superseded: 'Replaced by a newer review',
  no_case: 'No review needed',
  retired: 'Review closed',
  tombstoned: 'Left the library',
} satisfies Record<TransitionOutcome, string>

export const coverHistoryLabels = {
  automatic_prepared: 'Cover choices prepared',
  owner_retry_prepared: 'Cover choices prepared again',
  superseded: 'Cover choices replaced',
  selected: 'Cover chosen',
  kept_incumbent: 'Current cover kept',
  no_action: 'No cover change',
  stale: 'Cover choices out of date',
} satisfies Record<CoverHistoryOutcome, string>

export const coverSourceLabels = {
  abs: 'Audiobookshelf',
  epub: 'EPUB file',
  hardcover: 'Hardcover',
  open_library: 'Open Library',
  inventaire: 'Inventaire',
  audible_catalog: 'Audible',
  itunes_search: 'Apple Books',
  retained: 'Replaced cover',
} satisfies Record<CoverSourceKind, string>

// A cover policy's notes and a cover's omission reasons reach the browser
// inside documents the transport hands back unnarrowed, so they are open
// here: each known code has owner words and any other reads as one neutral
// sentence, never as its code.
const coverNoteLabels: Readonly<Record<string, string>> = {
  provider_fetching: 'Sources are still being fetched',
  current_cover_kept: 'The current cover has no fault',
  deterministic_confirmed_order: 'Confirmed covers are ranked in a fixed order',
  no_confirmed_candidates: 'No cover is confirmed for this book',
  duplicate_preview: 'Same image as another cover',
  preview_byte_limit: 'Image too large to preview',
  aggregate_byte_limit: 'Left out to keep the set small',
  shortlist_limit: 'Beyond the number of covers compared',
  source_absent: 'No cover at this source',
  source_rejected: 'The source refused the image',
  source_invalid_declaration: 'The image was not what the source declared',
  source_unsupported_format: 'Unsupported image format',
  source_oversized: 'Image too large',
  source_decode_failed: 'The image could not be read',
  source_animated_or_multiframe: 'Animated or multi-frame image',
  source_unsafe_remote: 'The image address was not safe to fetch',
  source_unavailable: 'The source was unavailable',
  source_source_changed: 'The image changed while it was read',
  source_timeout: 'The source did not answer in time',
}
export const coverNoteLabel = (code: string, audiobook = false) =>
  coverFaultLabel(code, audiobook) ?? coverNoteLabels[code] ?? 'Another cover rule applies'

// A measured cover rule's reason, from the policy report's stage, a switch or
// a suggestion, in the order Covers' Show filter lists them (#1363).
export const coverFaultCodes = [
  'wrong_shape',
  'sharper_copy',
  'below_floor',
  'unreadable',
  'edition_language',
  'edition_preference',
  'title_names_other_work',
  'current_contradicted',
] as const
export type CoverFaultCode = (typeof coverFaultCodes)[number]
const coverFaultLabels: Readonly<Record<Exclude<CoverFaultCode, 'wrong_shape'>, string>> = {
  title_names_other_work: 'Title names another book',
  current_contradicted: "Cover's source names another book",
  unreadable: 'Unreadable image',
  below_floor: 'Under 300 px',
  edition_language: 'Edition in another language',
  sharper_copy: 'Sharper copy available',
  edition_preference: 'Edition cover',
}
const isCoverFault = (code: string): code is CoverFaultCode =>
  (coverFaultCodes as readonly string[]).includes(code)
/** The fault label a pill shows; the shape fault names the work's medium. */
export const coverFaultLabel = (code: string, audiobook: boolean): string | null =>
  !isCoverFault(code)
    ? null
    : code === 'wrong_shape'
      ? audiobook
        ? 'Book shape on an audiobook'
        : 'Square on an ebook'
      : coverFaultLabels[code]
interface CoverSize {
  readonly width: number
  readonly height: number
}
/**
 * The line that says why a cover was switched or is suggested. `before` is
 * the cover that was there and `after` the one that replaces it; a reason
 * that needs a size it does not have, or a fault never switched, has none.
 */
export const coverReasonLine = (
  code: string,
  {
    audiobook,
    before,
    after,
    language,
    filled,
  }: {
    audiobook: boolean
    before: CoverSize | null
    after: CoverSize | null
    language: string | null
    /** The switch filled an empty cover rather than replacing a picture. */
    filled: boolean
  },
): string | null => {
  if (code === 'wrong_shape')
    return audiobook
      ? 'Square art for an audiobook whose cover was book-shaped.'
      : 'Book-shaped art for an ebook whose cover was square.'
  if (code === 'below_floor')
    return before
      ? `The cover was ${String(before.width)} × ${String(before.height)} px, under 300 px on its short side.`
      : null
  if (code === 'sharper_copy') {
    if (!before || !after) return null
    const times = Math.floor(
      Math.min(after.width, after.height) / Math.min(before.width, before.height),
    )
    return times >= 2 ? `Same art, ${String(times)} times larger.` : null
  }
  if (code === 'edition_language')
    return language ? `The cover was from an edition in ${language}.` : null
  if (code === 'edition_preference') return "A cover from this book's edition."
  if (code === 'unreadable')
    return filled
      ? 'Audiobookshelf had no image for the cover.'
      : 'Mechanical Librarian could not read the previous cover.'
  return null
}

// Server identifiers with no meaning for a reader; never shown as a label.
export const opaqueSource = /^(?:local|evidence|provider)_[0-9a-f]+$/iu
// A provider's record reference, named by its provider: `audible-product-B08…`
// is `Audible product B08…`. Anything else stays the bounded text it is.
const candidateReferencePrefixes = [
  ['audible-product-', 'Audible product'],
  ['audnexus-book-', 'Audnexus book'],
  ['google-books-volume-', 'Google Books volume'],
  ['inventaire-edition-', 'Inventaire edition'],
  ['inventaire-work-', 'Inventaire work'],
  ['itunes-collection-', 'Apple Books collection'],
  ['open-library-edition-', 'Open Library edition'],
  ['open-library-work-', 'Open Library work'],
  ['audiosilo-recording-', 'AudioSilo recording'],
  ['hardcover-edition-', 'Hardcover edition'],
  ['hardcover-work-', 'Hardcover work'],
] as const
export const candidateReference = (value: string) => {
  const prefix = candidateReferencePrefixes.find(([code]) => value.startsWith(code))
  const text = prefix ? `${prefix[1]} ${value.slice(prefix[0].length)}` : value
  return text.length > 160 ? `${text.slice(0, 157)}…` : text
}

// A language code reads as its name with the code beside it, `English (en)`;
// the code stays because a name and a code are different values a policy
// tells apart. A value that is not a language tag, or that the runtime cannot
// name, is shown as it is.
export const languageName = (value: string) => {
  if (!/^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$/u.test(value)) return value
  try {
    const name = new Intl.DisplayNames(undefined, { type: 'language', fallback: 'none' }).of(value)
    return name && name.toLowerCase() !== value.toLowerCase() ? `${name} (${value})` : value
  } catch {
    return value
  }
}

// A retained language observation names its language as the field value
// beside it does: `Language: pt-BR` reads `Language: Brazilian Portuguese
// (pt-BR)`, region and script included (#1286). The server sends the value the
// row states, and the first whole word equal to it is named, so the sentence
// around it can be reworded (#1802). An undetermined language keeps its tag,
// since the observation already says it is undetermined, and a value that is
// not a tag is shown as it is.
export const observationText = (row: { observation: string; language: string | null }) => {
  const { observation, language } = row
  if (language === null || language.toLowerCase() === 'und') return observation
  const name = languageName(language)
  if (name === language) return observation
  // A value languageName names is tag-shaped, so it needs no escaping.
  const match = new RegExp(`(?<![A-Za-z0-9-])${language}(?![A-Za-z0-9-])`, 'u').exec(observation)
  return match === null
    ? observation
    : observation.slice(0, match.index) + name + observation.slice(match.index + language.length)
}

// Under a heading that already names the field, a value drops its own
// "Title: " prefix, so the field is named once.
export const fieldObservationText = (
  row: { observation: string; language: string | null },
  destination: TargetDestination,
) => {
  const text = observationText(row)
  const prefix = `${destinationLabel(destination)}: `
  return text.startsWith(prefix) ? text.slice(prefix.length) : text
}

// A library value inside a sentence written as one string: a right-to-left
// value is marked, so it never reorders the words around it (#2558). `Isolates`
// renders the sentence and turns each mark into a `<bdi>`; a value that is an
// element's own text sits in a `<bdi>` directly.
const RIGHT_TO_LEFT = /[\u0590-\u08ff\ufb1d-\ufdff\ufe70-\ufefc]/u
export const isolated = (value: string) =>
  RIGHT_TO_LEFT.test(value) ? `\u2068${value}\u2069` : value

// One vocabulary for every preparation count, in the masthead and the run line
// alike (#1366); a count not yet known reads as an ellipsis, never 0. Only the
// ready count stands at zero, so a quiet run is not a wall of zeros (#641).
// Each phrase keeps ordinary spaces and is rendered by CountPhrases, which keeps
// the number with its first word whenever the two fit on a line (#1013, #1366).
export const preparationOutcomes = (
  counts: {
    readonly ready: number
    readonly recorded: number
    readonly not_matched: number
    readonly failed: number
  } | null,
) =>
  [
    [counts?.ready, 'ready to browse'] as const,
    [counts?.recorded, 'recorded, nothing to decide'] as const,
    [counts?.not_matched, 'not matched'] as const,
    [counts?.failed, 'could not finish'] as const,
  ]
    .filter(([count], index) => index === 0 || count !== 0)
    .map(([count, words]) => `${count === undefined ? '…' : String(count)} ${words}`)

export const evidenceRoleLabel = (role: EvidenceRole) =>
  ({
    local_presence: 'Already in the library',
    external_corroboration: 'Confirms this value',
    external_observation: 'Reports this value',
  })[role]

const coverReviewerNames: Record<string, string> = {
  'openai/gpt-6-luna': 'GPT-6 Luna',
  'xiaomi/mimo-v2.6-flash': 'MiMo 2.6 Flash',
  'qwen/qwen3.8-flash': 'Qwen 3.8 Flash',
  'mistralai/ministral-3b-2512': 'Ministral 3B',
  'openai/gpt-5.6-luna': 'GPT-5.6 Luna',
  'mistralai/mistral-small-2603': 'Mistral Small 4',
  'anthropic/claude-sonnet-5.5': 'Claude Sonnet 5.5',
}

export const coverReviewerLabel = (model: string) =>
  coverReviewerNames[model] ? `${coverReviewerNames[model]} (${model})` : model

// The pinned lab families by name (ADR-0109 s2), and each task by the name
// Settings → Reviewer gives its row.
export const modelFamilyLabels = {
  claude_haiku: 'Claude Haiku',
  claude_sonnet: 'Claude Sonnet',
  claude_opus: 'Claude Opus',
  gpt_luna: 'GPT Luna',
  gpt_terra: 'GPT Terra',
  gpt_sol: 'GPT Sol',
} satisfies Record<ModelFamily, string>
export const reviewerTaskNames = {
  cover_observation: 'Cover reviewer',
  description_rewrite: 'Description adviser',
  cover_taste_build: 'Taste profile',
  cover_taste_judge: 'Suggestions',
} satisfies Record<ReviewerTask, string>

// A reviewer's state, inside `Advisory availability: …` (#1286).
// `validating` is the page's own word while a key is being checked.
export const reviewerStateLabels = {
  configured: 'configured',
  validating: 'checking',
  usable: 'ready to use',
  unconfigured: 'not configured',
  invalid_key: 'API key refused',
  quota_exhausted: 'out of credit',
  rate_limited: 'limiting requests',
  model_unavailable: 'model unavailable',
  model_text_only: 'model reads text only',
  malformed_response: 'unreadable response',
  unreachable: 'unreachable',
  response_too_large: 'answer too large',
  timed_out: 'timed out',
  data_policy_refused: 'refused by data policy',
  image_limit_exceeded: 'too many images',
  spend_limit_reached: 'spending limit reached',
  request_refused: 'request refused',
} satisfies Record<ReviewerState | 'validating', string>
// What a configured reviewer's failure asks the owner to change, wherever the
// failure is shown: reviewer access in Settings and a failed cover review.
export const reviewerFailureCopy = {
  invalid_key: 'The reviewer’s API key was refused. Replace it in Settings → Reviewer, then retry.',
  quota_exhausted:
    'The reviewer’s service is out of credit. This comparison is asked for again once the service has credit.',
  rate_limited: 'The reviewer’s service is limiting requests. Wait, then retry.',
  model_unavailable:
    'The reviewer model is unavailable. Choose another model in Settings → Reviewer.',
  model_text_only:
    'The reviewer model cannot read images. Choose a vision model in Settings → Reviewer.',
  malformed_response: 'The reviewer’s answer could not be read. Retry later.',
  unreachable: 'The reviewer could not be reached. Check network access, then retry.',
  response_too_large:
    'The reviewer’s answer was too large to read. Retry later, or choose another model in Settings → Reviewer.',
  timed_out:
    'The reviewer did not answer in time. Retry, or choose a faster model in Settings → Reviewer.',
  data_policy_refused:
    'No provider for this model accepts your OpenRouter data policy. Change your privacy settings on OpenRouter, or choose another model in Settings → Reviewer.',
  image_limit_exceeded:
    'The reviewer model accepts fewer images than this review sends. Choose another vision model in Settings → Reviewer.',
  spend_limit_reached:
    'The reviewer’s service reached the spending limit set on your account. This comparison is asked for again once the limit is raised or resets.',
  request_refused:
    'The reviewer’s service refused the request. Retry later, or choose another model in Settings → Reviewer.',
  // A cover comparison only (#2773).
  daily_limit:
    'Mechanical Librarian reached its daily limit of cover comparisons. This comparison is asked for again when the limit resets.',
  // A cover comparison only (ADR-0120); a model without a price says
  // `noPriceModel` instead (reviewerSpending.ts).
  spending_limit: coverSpendingCopy,
  // Held while no read may ask (ADR-0120).
  spending_held: coverHeldCopy,
  // A pause for unconfirmed charges names its service: `unconfirmedBookCopy`
  // (reviewerPauses.ts).
} satisfies Record<Exclude<CoverReviewerFailureCode, 'unconfirmed_charges'>, string>
