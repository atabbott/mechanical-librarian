import type { DuplicateGroup, DuplicateTier } from './api/http'

// Words both Library → Duplicates route files say (#1342).

export const count = (n: number, one: string, many: string) =>
  `${String(n)} ${n === 1 ? one : many}`
export const byAuthors = (authors: readonly string[]) => authors.join(', ')
export const formatLabel = (format: string) => format.toUpperCase()
export const tierLabel: Record<DuplicateTier, string> = {
  same_file: 'Same file',
  same_edition: 'Same edition',
  same_work: 'Same work',
}

/** Works a page of the Duplicates list shows, as a page of Works does (#2194). */
export const DUPLICATES_PAGE_SIZE = 25
/** The page that lists a group, counted from 1. */
export const pageOf = (groups: readonly DuplicateGroup[], key: string) =>
  Math.floor(
    Math.max(
      0,
      groups.findIndex((g) => g.key === key),
    ) / DUPLICATES_PAGE_SIZE,
  ) + 1

/**
 * The form a search and what it searches are compared in. As in the Library's
 * search, either Unicode form of a letter reads the same, and Turkish İ and ı
 * read as a plain i (#2556); a letter whose case changes its length, such as
 * ß, matches only itself here.
 */
export const searchFold = (value: string) =>
  value
    .normalize('NFD')
    .toLowerCase()
    .replace(/[iı]\u0307*/gu, 'i')
    .normalize('NFC')
