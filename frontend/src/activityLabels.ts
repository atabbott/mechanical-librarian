import type { ActivityCategory, ActivityEventView } from './api/http'
import { formatDay } from './dates'
import { writeStateLabels } from './labels'
// The words the Activity ledger reads in.
// The ledger's result words. A ledger state is open on the wire, since the
// ledger also carries records of a type this build does not know, so a state
// outside these reads as `Recorded`. A withdrawal reads `Recorded` beside the
// server's own `Withdrawn` change, so the row does not say it twice (#1286).
const ledgerStateLabels: Readonly<Record<string, string>> = {
  ...writeStateLabels,
  accept: 'Accepted',
  keep_current: 'Kept current',
  // A keep that went back on the case's own write (#1523).
  went_back: 'Went back',
  reject: 'Rejected',
  owner_entered: 'Entered by you',
  withdraw: 'Recorded',
  completed: 'Completed',
  unavailable: 'Unavailable',
  // A book link the owner made, changed or withdrew (#1477).
  linked: 'Linked',
  link_changed: 'Link changed',
  link_withdrawn: 'Link withdrawn',
  // An identifiers file import (#1478); its withdrawal reads `Recorded`.
  imported: 'Imported',
}
// A change stopped only by a lost connection is still waiting to be prepared
// again, so it reads as waiting rather than as a stopped stale (#1402). One
// that closed because the work changed says so, without claiming nothing was
// written: an earlier attempt may have landed (#1542). A cover chosen under
// another Book matching level closes saying that (#1355).
const staleLabels: Readonly<Record<string, string>> = {
  connection: 'Waiting to retry',
  target_changed: 'Closed because the work changed',
  matching_changed: 'Closed because Book matching changed',
}
export const stateLabel = (
  state: string,
  advice?: 'description' | 'cover',
  failure?: string | null,
) =>
  (state === 'stale' && failure ? staleLabels[failure] : undefined) ??
  (advice === 'description'
    ? {
        completed: 'Description advice completed',
        succeeded: 'Description advice completed',
        failed: 'Description advice failed',
      }[state]
    : advice === 'cover'
      ? {
          completed: 'Cover review completed',
          unavailable: 'Cover review unavailable',
          failed: 'Cover review failed',
          selected: 'Your cover choice recorded',
          retry: 'Cover retried by you',
        }[state]
      : undefined) ??
  ledgerStateLabels[state] ??
  'Recorded'
// What the owner calls a record, on the row and on the control that filters
// for it, so a chip and the rows it selects never use different words. The
// filter axis is still the durable event type the ledger is indexed by; only
// the language is the owner's.
export const categoryLabel: Record<ActivityCategory, string> = {
  owner: 'Your choice',
  automatic: 'Automatic choice',
  policy: 'Policy change',
  recovery: 'Hold or retry',
}
// What current state adds beside a row's recorded result (#1711). The result
// stays true history; the note says what the owner needs to know now. The
// short word fits the result column, and Details carries the sentence.
export type ActivityNote = NonNullable<ActivityEventView['note']>
export const noteLabel: Record<ActivityNote, string> = {
  asked_again: 'Asked again',
  asked_again_choices: 'Asked again',
  asked_again_matching: 'Asked again',
  asked_again_matching_written: 'Asked again',
  asked_again_resume: 'Asked again',
  asked_again_retired: 'Asked again',
  asked_again_value: 'Asked again',
  asked_again_withdrawn: 'Asked again',
  cover_stopped: 'Stopped',
  held: 'Held by you',
  held_back: 'Held back',
  retry_spent: 'Stopped trying',
  retry_stopped: 'Stopped trying',
  retry_waiting: 'Waiting to retry',
  title_stopped: 'Stopped',
  waiting_for_check: 'Waiting for check',
  waiting_for_link: 'Waiting for book link',
  waiting_for_preparation: 'Waiting for preparation',
}
// The record's answer the work's current case asks again says why (#2039):
// each reason has its sentence; `asked_again` is any other reason.
export const noteSentence: Record<ActivityNote, string> = {
  asked_again: 'This choice no longer counts, so the field asks you again.',
  asked_again_choices: 'The choices changed after this choice, so the field asks you again.',
  asked_again_value:
    'The value in Audiobookshelf changed after this choice, so the field asks you again.',
  asked_again_withdrawn:
    'You withdrew a later choice, so this one came back and the field asks you again.',
  asked_again_resume: 'Resume automatic handling did not finish, so the field asks you again.',
  asked_again_retired:
    'This choice was not written before the upgrade, so the field asks you again.',
  asked_again_matching:
    'Book matching changed what this field offers, so this choice no longer counts. The field needs your choice again.',
  // The server names a choice it had already written and verified (#1355).
  asked_again_matching_written:
    'Book matching changed what this field offers, so this choice no longer counts. The field needs your choice again, and Audiobookshelf keeps the value already written.',
  held: 'Your earlier choice holds this field, so this is not written until you choose Resume automatic handling.',
  held_back: 'Automatic is off, so this is not written until you turn it on again.',
  // A cover is never tried again; it waits to be chosen again (#2245).
  cover_stopped:
    'Mechanical Librarian stopped writing this cover. Choose the cover again from the work’s page.',
  // A stopped write is tried again within a day, at most 12 times (#2245).
  retry_waiting: 'Mechanical Librarian tries this change again within a day.',
  retry_stopped:
    'Mechanical Librarian tried this change 12 times and stopped. Try it again, or choose the field again.',
  // Its history has no room for another try, so only choosing again plans it.
  retry_spent:
    'Mechanical Librarian stopped trying this change. Choose the field again from the work’s page.',
  // Its write with the subtitle stopped and only the subtitle was answered, so
  // nothing writes the title until it is chosen (#2270).
  title_stopped:
    'Mechanical Librarian stopped writing this title when its write with the subtitle stopped. Choose the title again from the work’s page.',
  waiting_for_check:
    'Book matching changed, so this change waits until this work is checked again.',
  waiting_for_link:
    'The book link changed, so this change waits until this work is prepared again.',
  waiting_for_preparation:
    'This work was read again, so this change waits until this work is prepared again.',
}
// Details' sentence for a row's note. The row is the decision's own event, so
// its state is the decision's outcome; whether the choice was written and
// verified comes from the server as its own note (#1355).
export const noteDetail = (note: ActivityNote) => noteSentence[note]
// A ledger day heading; each row under it states only its time.
export const dayHeading = (value: number | null) =>
  value === null ? 'Date not recorded' : formatDay(value)

// Changes wait for their works to be prepared again while the owner has
// preparation paused, so nothing else moves them (#2260).
export const preparationPausedPill = 'Preparation paused'
export const preparationPausedCopy = (waiting: number) =>
  waiting === 0
    ? null
    : {
        heading: 'Preparation is paused',
        paragraph:
          waiting === 1
            ? '1 change waits until its work is prepared again. Resume preparation to continue.'
            : `${String(waiting)} changes wait until their works are prepared again. Resume preparation to continue.`,
      }
