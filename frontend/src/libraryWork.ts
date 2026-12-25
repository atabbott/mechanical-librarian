// How a Library work row and its summary name a work, shared by the Library
// route, its works column and the work summary it shows.
import type { LibraryWorkView } from './api/http'

export const authorLine = (work: LibraryWorkView) =>
  work.authors.length ? work.authors.join(', ') : 'Author details unavailable'
// A work with a review case opens that case; one with only a published report
// is addressed by the report itself, and the server names which rather than
// leaving it to be read off the URL's shape -- a prefix sniff would silently
// re-orphan this evidence the next time a route is renamed. Deciding it once
// here keeps the row and the panel agreeing on what is openable.
export const reportEvidenceUrl = (work: LibraryWorkView) =>
  work.detailKind === 'report' ? work.detailUrl : null

export const workCount = (count: number) =>
  `${count.toLocaleString('en-US')} ${count === 1 ? 'work' : 'works'}`
/** What to do when a read keeps failing, said once on a screen (#1765). */
export const RESTART_SENTENCE = 'If trying again does not help, restart Mechanical Librarian.'
/**
 * A name or title, bounded to what the search route and the backend accept,
 * for a Library search that opens one work.
 *
 * The two bounds count differently: the route's ``bounded`` (router.tsx) tests
 * ``value.length``, which is UTF-16 units, while the backend's `max_length=128`
 * counts characters. At most 128 units therefore satisfies both, and bounding
 * by characters does not -- 127 ASCII plus one astral character is 128
 * characters but 129 units, which the route drops entirely. So the slice is by
 * units, and a trailing high surrogate left behind by it is dropped rather than
 * sent as half a character. The name is composed first, so the slice never cuts
 * a mark from its letter, which would match another word (#2556).
 */
export const boundedSearchName = (name: string) => {
  const bounded = name.normalize('NFC').slice(0, 128)
  const last = bounded.charCodeAt(bounded.length - 1)
  return last >= 0xd800 && last <= 0xdbff ? bounded.slice(0, -1) : bounded
}
