import type { DuplicateGroup, DuplicateTier } from './api/http'

// Words both Library → Duplicates route files say (#1342).

export const count = (n: number, one: string, many: string) =>
  `${String(n)} ${n === 1 ? one : many}`
export const byAuthors = (authors: readonly string[]) => authors.join(', ')
export const formatLabel = (format: string) => format.toUpperCase()
export const members = (group: DuplicateGroup) => group.members.map((m) => m.key).join('\n')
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

/** Letters whose mark Unicode does not split off, and the final sigma. */
const PLAIN_LETTERS: Readonly<Record<string, string>> = {
  ł: 'l',
  ø: 'o',
  đ: 'd',
  ı: 'i',
  ħ: 'h',
  ŧ: 't',
  ß: 'ss',
  æ: 'ae',
  œ: 'oe',
  ς: 'σ',
}

/**
 * The form a search and what it searches are compared in, as `search_fold`
 * folds the Library's (#2794): without case, the accents of Latin, Greek and
 * Cyrillic letters, Arabic and Hebrew vowel marks, or invisible spelling marks.
 */
export const searchFold = (value: string) =>
  value
    .normalize('NFD')
    .replace(
      /[\u00ad\u061c\u200c\u200e\u200f\u2060\ufeff]|\u200d|[\u0300-\u036f\u064b-\u0652\u0670]|\u0640|(?=[\u0591-\u05c7])\p{Mn}/gu,
      '',
    )
    .toLowerCase()
    .replace(/[łøđıħŧßæœς]/gu, (letter) => PLAIN_LETTERS[letter] ?? letter)
    .normalize('NFC')

const plain = (path: string) => path.replace(/\/+/gu, '/').replace(/\/$/u, '')
const folders = (path: string) => {
  const parts = plain(path).split('/')
  return parts.map((_, i) => parts.slice(0, i + 1).join('/'))
}

/** The folders to move, each once, and how many are left out because a copy to
 * keep lies in them, so that moving one would move that copy as well (#2807). */
export function foldersToMove(moved: readonly string[], kept: readonly string[]) {
  const holding = new Set(kept.flatMap(folders))
  const all = [...new Map(moved.map((path) => [plain(path), path]))]
  const paths = all.filter(([folder]) => !holding.has(folder)).map(([, path]) => path)
  return { paths, left: all.length - paths.length }
}

/** Each member that is one stored file with another, by key, with every
 * member of its stored file in list order (#1344). */
export function storedFiles(group: DuplicateGroup): Map<string, readonly string[]> {
  const parent = new Map<string, string>()
  const find = (key: string) => {
    let at = key
    for (let up = parent.get(at); up !== undefined; up = parent.get(at)) at = up
    return at
  }
  for (const m of group.members) {
    if (m.link_to === null) continue
    const [from, to] = [find(m.key), find(m.link_to)]
    if (from !== to) parent.set(from, to)
  }
  const classes = new Map<string, string[]>()
  for (const m of group.members) {
    const at = find(m.key)
    classes.set(at, [...(classes.get(at) ?? []), m.key])
  }
  const found = new Map<string, readonly string[]>()
  for (const keys of classes.values())
    if (keys.length > 1) for (const key of keys) found.set(key, keys)
  return found
}
/** How many of a group's files are links, those not shown included: a stored
 * file's paths past its first, which free no space when removed and never count
 * as copies. */
export function linksIn(group: DuplicateGroup) {
  const files = storedFiles(group)
  const stored = new Set(group.members.map((m) => files.get(m.key)?.[0] ?? m.key))
  return group.members.length - stored.size + group.links_not_shown
}
/** A group's copies: the files not shown included, its links not. */
export const copiesIn = (group: DuplicateGroup) =>
  group.members.length + group.files_not_shown - linksIn(group)
