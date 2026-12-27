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
// The rows as typed: blank rows left out, a blank number none. Text the owner
// has not changed since the field or a suggestion gave it stays as it was.
export const typedSeries = (
  rows: readonly SeriesRow[],
  listed: readonly SeriesEntry[],
): readonly SeriesEntry[] => {
  const names = new Set(listed.map((entry) => entry.name))
  const numbers = new Set(listed.map((entry) => entry.sequence))
  return rows
    .map(({ name, number }) => ({
      name: names.has(name) ? name : nameText(name),
      sequence: (numbers.has(number) ? number : nameText(number)) || null,
    }))
    .filter((entry) => entry.name || entry.sequence)
}
// The list Audiobookshelf leaves: the series the book already has come first,
// in its order and capitals, and new ones after them. It knows a series by its
// name in small letters. The server refuses any other form rather than
// rewriting it, so the form puts them so (#2110).
export const storedSeries = (
  typed: readonly SeriesEntry[],
  current: unknown,
): readonly SeriesEntry[] => {
  const held = seriesList(current)
  const kept = held.flatMap(({ name }) => {
    const own = typed.find((entry) => entry.name.toLowerCase() === name.toLowerCase())
    return own ? [{ name, sequence: own.sequence }] : []
  })
  const names = new Set(held.map((entry) => entry.name.toLowerCase()))
  return [...kept, ...typed.filter((entry) => !names.has(entry.name.toLowerCase()))]
}
export const repeatedSeries = (typed: readonly SeriesEntry[]) =>
  new Set(typed.map((entry) => nameKey(entry.name))).size !== typed.length
export const longNumber = (number: string | null, bytes: number) =>
  new TextEncoder().encode(number ?? '').length > bytes
