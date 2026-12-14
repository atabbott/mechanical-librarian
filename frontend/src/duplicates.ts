import type { DuplicateTier } from './api/http'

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
