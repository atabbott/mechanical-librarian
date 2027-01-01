import { Isolates } from './Isolates'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { useRef, useState } from 'react'
import { flushSync } from 'react-dom'
import type { RefObject } from 'react'

import { ApiError, TARGET_DESTINATIONS, refusalCopy, uncertainWriteOutcome } from '../api/http'
import type {
  ReviewHttp,
  TargetDestination,
  UpgradeNotice as UpgradeNoticeData,
  UpgradeNoticeView,
} from '../api/http'
import { bookSearch } from '../coverDecision'
import { destinationLabel, destinationPhrase, isolated, listPhrase } from '../labels'
import { useLibraryName } from '../libraryNames'
import { queryWorkClass, useRequiredQuery as useQuery } from '../queryWork'
import { useKeptUntil } from '../restorePointDay'
import { Button } from './Button'

/**
 * After an upgrade regenerated the derived rows, Activity and the Attention
 * rail say how many of the owner's answers were kept and how many are asked
 * again, until the owner dismisses it (ADR-0108, #2039). Activity also lists
 * what the upgrade set aside, each linking to the field asked again, and says
 * how many writes Audiobookshelf may have received just before it (#2200),
 * whether a policy check was stopped, how many questions the reviewer was
 * asked, which fields the new version writes for the first time and that a
 * restore point is kept, while it still holds the copy this upgrade took
 * (#2195), and what a policy option the owner uses now also does (#1347). When an upgrade's ledger migrations reset anything, Activity lists
 * what, first, in the server's own words (#2156). The lists cover every
 * upgrade since the last dismissed notice.
 * The Attention rail says one sentence only, never the
 * writes: the new fields' when there are any, or else the first, which
 * counts what was reset when anything was (#2155, #2184, #2156). Both places read one query, so a dismissal in either hides it in
 * both.
 */
const upgradeNoticeKey = ['upgrade-notice'] as const

/** Whether a regeneration that kept every answer and asked none again is said. */
export const SHOW_ALL_KEPT_NOTICE = true

const count = (value: number) => value.toLocaleString('en-US')

// Every sentence the notice says, in one place (draft copy, #2039 page v5).
const upgradeNoticeCopy = {
  askedAgainOneOfSome: () => '1 of your answers is asked again after the upgrade.',
  askedAgainSomeOfSome: (asked: number) =>
    `${count(asked)} of your answers are asked again after the upgrade.`,
  eachSaysWhy: () => 'Each one says why.',
  otherKeptOne: () => 'The other one was kept.',
  otherKeptSome: (kept: number) => `The other ${count(kept)} were kept.`,
  askedAgainOnlyOne: () => 'Your 1 answer is asked again after the upgrade.',
  askedAgainAll: (asked: number) =>
    `All ${count(asked)} of your answers are asked again after the upgrade.`,
  keptOnlyOne: () => 'After the upgrade, your 1 answer was kept.',
  keptAll: (kept: number) => `After the upgrade, all ${count(kept)} of your answers were kept.`,
  // While answers are still unchecked and nothing is preparing, no total.
  askedAgainAndKept: (asked: number, kept: number) =>
    `${count(asked)} of your answers ${asked === 1 ? 'is' : 'are'} asked again after the upgrade and ${count(kept)} ${kept === 1 ? 'was' : 'were'} kept.`,
  askedAgainSoFar: (asked: number) =>
    `${count(asked)} of your answers ${asked === 1 ? 'is' : 'are'} asked again after the upgrade.`,
  keptSoFar: (kept: number) =>
    `${count(kept)} of your answers ${kept === 1 ? 'was' : 'were'} kept after the upgrade.`,
  preparing: () => 'Preparing your library after the upgrade.',
  soFar: (kept: number, asked: number) =>
    asked === 0
      ? `So far ${count(kept)} of your answers ${kept === 1 ? 'was' : 'were'} kept.`
      : kept === 0
        ? `So far ${count(asked)} of your answers ${asked === 1 ? 'was' : 'were'} asked again.`
        : `So far ${count(kept)} of your answers ${kept === 1 ? 'was' : 'were'} kept and ${count(asked)} ${asked === 1 ? 'was' : 'were'} asked again.`,
  // What the upgrade set aside (#2155): `things` counts the listed works and
  // a stopped policy check.
  setAside: (things: number) =>
    things === 1
      ? 'The upgrade set aside 1 thing you had started. It is listed below.'
      : `The upgrade set aside ${count(things)} things you had started. Each is listed below.`,
  setAsideBrief: (things: number) =>
    things === 1
      ? 'The upgrade set aside 1 thing you had started. Activity lists it.'
      : `The upgrade set aside ${count(things)} things you had started. Activity lists them.`,
  // What the upgrade's ledger migrations reset (#2156): the server's words
  // follow as a list.
  reset: 'The upgrade reset:',
  resetBrief: (things: number) =>
    things === 1
      ? 'The upgrade reset 1 thing. Activity lists it.'
      : `The upgrade reset ${count(things)} things. Activity lists them.`,
  resumeClosed: 'Resume automatic handling was closed for these fields, and each is asked again:',
  descriptionAsked:
    'Descriptions you chose before 0.40.0 that were not yet in Audiobookshelf are asked again:',
  coverAsked:
    'Originals you put back and larger copies of the current cover that were not yet written are asked again:',
  // After the work's title, which links to the field asked again: `{title}, {field}`.
  workField: (field: string) => `, ${field}`,
  untitledWork: (field: string, library: string) => `${field} of a work in ${library}`,
  showAll: (works: number) => `Show all ${count(works)}`,
  policySettled:
    'A policy change that was still checking works was stopped. It reads as finished with failures.',
  reviewerRequests: (questions: number) =>
    questions === 1
      ? 'Since the upgrade, the reviewer has been asked 1 question it had not answered before.'
      : `Since the upgrade, the reviewer has been asked ${count(questions)} questions it had not answered before.`,
  // Writes Audiobookshelf may have received before the upgrade, each read
  // back after it (#2200).
  writesKeptForReadback: (writes: number) =>
    writes === 1
      ? 'Audiobookshelf may have received 1 change just before the upgrade. It is checked there, and Activity shows what was found.'
      : `Audiobookshelf may have received ${count(writes)} changes just before the upgrade. Each is checked there, and Activity shows what was found.`,
  // `day` is Settings' day, on one line, until it passes (#2187).
  restorePointKept: (day: string | null) =>
    day === null
      ? 'A copy of the database from before the latest upgrade is kept.'
      : `A copy of the database from before the latest upgrade is kept until ${day}.`,
  // Fields an upgrade allowed where the owner had given write permission (#2184).
  alsoWrites: (fields: string) =>
    `Mechanical Librarian now also writes the ${fields} in each library with write permission.`,
  // A policy option whose meaning the upgrade changed, for a library that
  // sends its field to Automatic (#1347).
  // The rail keeps to one sentence.
  genresAddTidiesBrief:
    'Add missing values for genres is now Tidy and add, which also renames and removes genres.',
  genresAddTidies:
    'Add missing values for genres is now Tidy and add. It now also renames genres as your genre list names them and removes names the list leaves out. To keep the genres you have, choose Fill only in ',
  genresAddTidiesPolicy: 'Policy',
  restorePointDelete: 'Delete it in Settings',
  restorePointWhen: ' once you are satisfied.',
  dismiss: 'Dismiss',
  notChanged: 'Nothing was changed. Try again.',
  noAnswer: 'No answer came back. Check whether the change took effect before pressing again.',
}

// The notice's sentences, or null when it says nothing.
const noticeSentences = (notice: UpgradeNoticeData, showAllKept: boolean): string[] | null => {
  const { asked_again: asked, kept, not_yet_checked: unchecked } = notice
  const copy = upgradeNoticeCopy
  if (notice.preparing)
    return asked + kept >= 1 ? [copy.preparing(), copy.soFar(kept, asked)] : [copy.preparing()]
  if (unchecked >= 1) {
    // Some answers are not yet checked, so the counts are no total.
    if (asked >= 1)
      return [kept >= 1 ? copy.askedAgainAndKept(asked, kept) : copy.askedAgainSoFar(asked)]
    return kept >= 1 && showAllKept ? [copy.keptSoFar(kept)] : null
  }
  if (asked >= 1 && kept >= 1)
    return [
      asked === 1 ? copy.askedAgainOneOfSome() : copy.askedAgainSomeOfSome(asked),
      ...(asked === 1 ? [] : [copy.eachSaysWhy()]),
      kept === 1 ? copy.otherKeptOne() : copy.otherKeptSome(kept),
    ]
  if (asked >= 1)
    return asked === 1
      ? [copy.askedAgainOnlyOne()]
      : [copy.askedAgainAll(asked), copy.eachSaysWhy()]
  if (kept >= 1 && showAllKept) return [kept === 1 ? copy.keptOnlyOne() : copy.keptAll(kept)]
  return null
}

// The sentence naming the fields the new version also writes, or null.
const alsoWrites = (notice: UpgradeNoticeData): string | null =>
  notice.added_destinations.length
    ? upgradeNoticeCopy.alsoWrites(listPhrase(notice.added_destinations.map(destinationPhrase)))
    : null

type SetAsideItem = UpgradeNoticeData['set_aside'][number]
type SetAsideKind = SetAsideItem['kind']

// The groups in the order the run set them aside, each with its sentence.
const setAsideGroups: readonly [SetAsideKind, string][] = [
  ['resume_closed', upgradeNoticeCopy.resumeClosed],
  ['description_asked', upgradeNoticeCopy.descriptionAsked],
  ['cover_asked', upgradeNoticeCopy.coverAsked],
]
// A group shows this many works until the owner asks for all of them.
const GROUP_SHOWN = 5

const isDestination = (value: string): value is TargetDestination =>
  (TARGET_DESTINATIONS as readonly string[]).includes(value)
// A field this build does not name stays a neutral word, never its code.
const fieldName = (destination: string) =>
  isDestination(destination) ? destinationLabel(destination) : 'A field'

const SetAsideWork = ({
  item,
  libraryName,
  focusRef,
}: {
  item: SetAsideItem
  libraryName: (name: string) => string
  /** Set on the first work Show all reveals, which then takes focus. */
  focusRef?: RefObject<HTMLLIElement | null> | undefined
}) => {
  const field = fieldName(item.destination)
  const focusable = { ref: focusRef, tabIndex: focusRef ? -1 : undefined }
  // A work preparation has not read again yet has no case to open. One that
  // has opens in Library on the field that is asked again, as Attention does,
  // titled or not; the whole line is the link, so its name says the field.
  const text =
    item.title === null
      ? upgradeNoticeCopy.untitledWork(field, libraryName(item.library))
      : `${isolated(item.title)}${upgradeNoticeCopy.workField(field)}`
  // One run inside the row's flex box, so a title in an element of its own
  // wraps with the words after it (#2558).
  const line = (
    <span>
      <Isolates text={text} />
    </span>
  )
  return (
    <li {...focusable}>
      {item.review_case_id === null ? (
        <span>{line}</span>
      ) : (
        <Link
          to="/library"
          search={{ ...bookSearch(item.review_case_id), field: item.destination }}
        >
          {line}
        </Link>
      )}
    </li>
  )
}

const SetAsideGroup = ({
  sentence,
  items,
  libraryName,
}: {
  sentence: string
  items: readonly SetAsideItem[]
  libraryName: (name: string) => string
}) => {
  const [all, setAll] = useState(false)
  const revealed = useRef<HTMLLIElement>(null)
  // Show all unmounts its button, so focus moves to the first work it
  // revealed (its link, where it has one), and the revealed works follow it
  // in the tab order.
  const showAll = () => {
    flushSync(() => setAll(true))
    const first = revealed.current
    if (!first) return
    ;(first.querySelector<HTMLElement>('a[href]') ?? first).focus()
  }
  const shown = all ? items : items.slice(0, GROUP_SHOWN)
  return (
    <div className="cm-upgrade-notice-group">
      <p>{sentence}</p>
      <ul>
        {shown.map((item, index) => (
          <SetAsideWork
            key={[item.connection, item.library, item.item_id, item.destination].join('/')}
            item={item}
            libraryName={libraryName}
            focusRef={index === GROUP_SHOWN ? revealed : undefined}
          />
        ))}
      </ul>
      {items.length > shown.length ? (
        <Button type="button" onClick={showAll}>
          {upgradeNoticeCopy.showAll(items.length)}
        </Button>
      ) : null}
    </div>
  )
}

export const UpgradeNotice = ({
  http,
  focusAfterDismiss,
  brief = false,
  progressLink = false,
  onProgress,
  preparationState,
  showAllKept = SHOW_ALL_KEPT_NOTICE,
}: {
  http: ReviewHttp
  /** One sentence, so the notice takes one line where width allows (the Attention rail): the added fields when an upgrade added any, else the first. */
  brief?: boolean
  progressLink?: boolean
  onProgress?: () => void
  preparationState?: 'active' | 'stopped'
  /** The surface's heading, which takes focus when a dismissal removes the notice. */
  focusAfterDismiss?: RefObject<HTMLElement | null>
  showAllKept?: boolean
}) => {
  const queryClient = useQueryClient()
  const section = useRef<HTMLElement>(null)
  const query = useQuery({
    queryKey: upgradeNoticeKey,
    queryFn: (context) => http.getUpgradeNotice(context.signal, queryWorkClass(context)),
    retry: false,
    // While the first new cases are checked, the counts move.
    refetchInterval: (current) => (current.state.data?.notice?.preparing ? 15_000 : false),
  })
  const dismissal = useMutation({
    mutationFn: (regenerationId: string) => http.dismissUpgradeNotice(regenerationId),
    retry: false,
    onSuccess: () => {
      // The dismissed notice takes its focused button with it; focus moved
      // elsewhere while the request ran is left where it is.
      const active = document.activeElement
      const hadFocus = active === document.body || !!section.current?.contains(active)
      queryClient.setQueryData<UpgradeNoticeView>(upgradeNoticeKey, (current) =>
        current ? { ...current, notice: null } : current,
      )
      if (hadFocus) focusAfterDismiss?.current?.focus()
    },
    // A notice dismissed elsewhere, or replaced by a newer regeneration, is
    // read again: it goes, or says the newer counts.
    onError: () => queryClient.invalidateQueries({ queryKey: upgradeNoticeKey }),
  })
  const notice = query.data?.notice
  // The restore point is read only while a notice is shown that says it
  // still holds this upgrade's own copy (#2195), from the query Settings
  // already keeps current, so a delete there changes the notice too.
  const restorePoint = useQuery({
    queryKey: ['restore-point'],
    queryFn: (context) => http.getRestorePoint(context.signal, queryWorkClass(context)),
    retry: false,
    enabled: !!notice?.restore_point_kept,
  })
  const keptDay = useKeptUntil(restorePoint.data?.deletes_at ?? null)
  const untitled = notice?.set_aside.some((item) => item.title === null) ?? false
  const names = useLibraryName(http, !!notice && untitled)
  if (progressLink && (notice || preparationState))
    return (
      <Link
        className="activity-progress-cue"
        onClick={(event) => {
          if (
            !onProgress ||
            event.metaKey ||
            event.ctrlKey ||
            event.shiftKey ||
            event.altKey ||
            event.button !== 0
          )
            return
          event.preventDefault()
          onProgress()
        }}
        from="/activity"
        to="/activity"
        search={(current) => current}
        hash="activity-library-progress"
      >
        {preparationState === 'stopped'
          ? 'Preparation stopped · View progress'
          : preparationState === 'active'
            ? notice
              ? notice.preparing
                ? 'Preparing after upgrade · View progress'
                : 'View preparation and upgrade details'
              : 'Preparing libraries · View progress'
            : 'View upgrade details'}
      </Link>
    )
  if (!notice) return null
  const copy = upgradeNoticeCopy
  const counted = noticeSentences(notice, showAllKept) ?? []
  const things = notice.set_aside_total + (notice.policy_check_settled ? 1 : 0)
  const reset = notice.reset
  // Activity lists what was reset above the sentences; the rail counts it.
  const lead = [
    ...(brief && reset.length >= 1 ? [copy.resetBrief(reset.length)] : []),
    ...(things >= 1 ? [brief ? copy.setAsideBrief(things) : copy.setAside(things)] : []),
    ...counted,
  ]
  const added = alsoWrites(notice)
  const kept = notice.restore_point_kept && !!restorePoint.data?.revision
  // The Attention rail leaves out the writes read back after the upgrade:
  // only Activity says them, first in its tail (#2200).
  const tail = [
    ...(!brief && notice.writes_kept_for_readback >= 1
      ? [copy.writesKeptForReadback(notice.writes_kept_for_readback)]
      : []),
    ...(notice.policy_check_settled ? [copy.policySettled] : []),
    ...(notice.reviewer_requests >= 1 ? [copy.reviewerRequests(notice.reviewer_requests)] : []),
    ...(added ? [added] : []),
  ]
  // What Tidy and add now also does, in its own paragraph with a way to Policy (#1347).
  const tidies = notice.changed_options.includes('genres_add_tidies')
  if (reset.length === 0 && lead.length === 0 && tail.length === 0 && !kept && !tidies) return null
  const groups = setAsideGroups
    .map(([kind, sentence]) => ({
      kind,
      sentence,
      items: notice.set_aside.filter((item) => item.kind === kind),
    }))
    .filter((group) => group.items.length > 0)
  const restoreLine = kept ? (
    <>
      {copy.restorePointKept(keptDay)}{' '}
      <Link to="/settings" search={{ group: 'access' }}>
        {copy.restorePointDelete}
      </Link>
      {copy.restorePointWhen}
    </>
  ) : null
  const stale = dismissal.error instanceof ApiError && dismissal.error.code === 'stale'
  return (
    // No live region: the counts re-read every 15 s while preparing and are
    // not announced again; only the dismissal's error is, as an alert.
    <section
      ref={section}
      className={`cm-library-handoff cm-upgrade-notice${brief ? ' cm-upgrade-notice-brief' : ''}`}
    >
      <div>
        {brief ? (
          // One sentence only, so the rail keeps its height: the fields the
          // new version also writes when there are any, so a field newly
          // written in the owner's libraries is never left unsaid there.
          <p>
            {added ??
              lead[0] ??
              tail[0] ??
              (tidies ? copy.genresAddTidiesBrief : copy.restorePointKept(keptDay))}
          </p>
        ) : (
          <>
            {reset.length ? (
              <div className="cm-upgrade-notice-group cm-upgrade-notice-reset">
                <p>{copy.reset}</p>
                <ul>
                  {reset.map((word) => (
                    <li key={word}>{word}</li>
                  ))}
                </ul>
              </div>
            ) : null}
            {lead.length ? <p>{lead.join(' ')}</p> : null}
            {groups.map((group) => (
              <SetAsideGroup
                key={group.kind}
                sentence={group.sentence}
                items={group.items}
                libraryName={names.name}
              />
            ))}
            {tidies ? (
              <p>
                {copy.genresAddTidies}
                <Link to="/policy" search={{ section: 'curation' }}>
                  {copy.genresAddTidiesPolicy}
                </Link>
                .
              </p>
            ) : null}
            {tail.length || restoreLine ? (
              <p>
                {tail.join(' ')}
                {tail.length && restoreLine ? ' ' : null}
                {restoreLine}
              </p>
            ) : null}
          </>
        )}
      </div>
      <div className="cm-library-handoff-action">
        <Button
          type="button"
          aria-disabled={dismissal.isPending || undefined}
          onClick={() => {
            if (!dismissal.isPending) dismissal.mutate(notice.regeneration_id)
          }}
        >
          {upgradeNoticeCopy.dismiss}
        </Button>
      </div>
      {dismissal.isError && !stale ? (
        <p role="alert">
          {uncertainWriteOutcome(dismissal.error)
            ? upgradeNoticeCopy.noAnswer
            : refusalCopy(dismissal.error, upgradeNoticeCopy.notChanged)}
        </p>
      ) : null}
    </section>
  )
}
