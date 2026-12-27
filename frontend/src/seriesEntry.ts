// The series an owner enters, each a name and an optional number (#2110).
import { nameKey, nameText } from './ownerText'

export interface SeriesEntry {
  readonly name: string
  readonly sequence: string | null
}
// One row of the form. Its id only keeps React's inputs apart.
export interface SeriesRow {
  readonly id: number
  readonly name: string
  readonly number: string
}
let lastRow = 0
export const seriesRow = (entry?: SeriesEntry): SeriesRow => ({
  id: ++lastRow,
  name: entry?.name ?? '',
  number: entry?.sequence ?? '',
})
// A form with no series opens with one row to fill in.
export const seriesRows = (entries: readonly SeriesEntry[]): readonly SeriesRow[] =>
  entries.length ? entries.map(seriesRow) : [seriesRow()]

export const seriesList = (value: unknown): readonly SeriesEntry[] =>
  Array.isArray(value)
    ? value.filter(
        (item): item is SeriesEntry =>
          typeof item === 'object' && item !== null && 'name' in item && 'sequence' in item,
      )
    : []
export const sameSeries = (left: readonly SeriesEntry[], right: unknown) => {
  const other = seriesList(right)
  return (
    left.length === other.length &&
    left.every(
      (entry, index) =>
        entry.name === other[index]?.name && entry.sequence === other[index].sequence,
    )
  )
}
// The rows as typed: blank rows left out, a blank number none.
export const typedSeries = (rows: readonly SeriesRow[]): readonly SeriesEntry[] =>
  rows
    .map((row) => ({ name: nameText(row.name), sequence: nameText(row.number) || null }))
    .filter((entry) => entry.name || entry.sequence)
// The list Audiobookshelf leaves: the series the book already has come first,
// in its order and spelling, and new ones after them. The server refuses any
// other form rather than rewriting it, so the form puts them so (#2110).
export const storedSeries = (
  typed: readonly SeriesEntry[],
  current: unknown,
): readonly SeriesEntry[] => {
  const held = seriesList(current)
  const kept = held.flatMap((entry) => {
    const match = typed.filter((item) => nameKey(item.name) === nameKey(entry.name))
    // Two held names may read as one; each keeps the row spelled as it is.
    const own = match.find((item) => item.name === nameText(entry.name)) ?? match[0]
    return own && !held.some((other) => other !== entry && nameText(other.name) === own.name)
      ? [{ name: entry.name, sequence: own.sequence }]
      : []
  })
  const keys = new Set(held.map((entry) => nameKey(entry.name)))
  return [...kept, ...typed.filter((item) => !keys.has(nameKey(item.name)))]
}
export const repeatedSeries = (typed: readonly SeriesEntry[]) =>
  new Set(typed.map((entry) => nameKey(entry.name))).size !== typed.length
