// The rows of the series form: a name and an optional number each (#2110).
import { useEffect, useRef } from 'react'
import type { ReactNode } from 'react'

import { displayValue } from '../api/http'
import type { OwnerControlView } from '../api/http'
import { nameKey, nameText } from '../ownerText'
import { longNumber, seriesRow, seriesRows } from '../seriesEntry'
import type { SeriesEntry, SeriesRow } from '../seriesEntry'

const sameName = (row: SeriesRow, entry: SeriesEntry) =>
  row.name !== '' && nameKey(row.name) === nameKey(entry.name)

export function SeriesRows({
  series,
  rows,
  setRows,
  label,
  problemId,
  invalid,
  notice,
}: {
  series: NonNullable<OwnerControlView['series']>
  rows: readonly SeriesRow[]
  setRows: (rows: readonly SeriesRow[]) => void
  label: string
  problemId: string
  invalid: boolean
  notice: ReactNode
}) {
  const group = useRef<HTMLFieldSetElement>(null)
  const addButton = useRef<HTMLButtonElement>(null)
  const numberWrong = rows.some((row) => longNumber(row.number, series.maxNumberBytes))
  // Where focus goes once the rows it depends on are drawn.
  const next = useRef<{ row: number } | 'add' | null>({ row: rows[0]?.id ?? 0 })
  useEffect(() => {
    const target = next.current
    next.current = null
    if (target === 'add') addButton.current?.focus()
    else if (target)
      group.current?.querySelector<HTMLInputElement>(`[data-row="${String(target.row)}"]`)?.focus()
  }, [rows])
  const change = (id: number, value: Partial<SeriesRow>) =>
    setRows(rows.map((row) => (row.id === id ? { ...row, ...value } : row)))
  const add = () => {
    const row = seriesRow()
    next.current = { row: row.id }
    setRows([...rows, row])
  }
  const remove = (id: number) => {
    const index = rows.findIndex((row) => row.id === id)
    const left = rows.filter((row) => row.id !== id)
    const beside = left[index] ?? left[index - 1]
    next.current = beside ? { row: beside.id } : 'add'
    setRows(left)
  }
  // A series a source gives joins the list, or gives its number to the one of
  // that name already there.
  const take = (entry: SeriesEntry) => {
    const same = rows.find((row) => sameName(row, entry))
    const row = same ? { ...same, number: entry.sequence ?? '' } : seriesRow(entry)
    next.current = { row: row.id }
    setRows(
      same
        ? rows.map((other) => (other.id === row.id ? row : other))
        : [...rows.filter((other) => other.name || other.number), row],
    )
  }
  const fill = (entries: readonly SeriesEntry[]) => {
    const list = seriesRows(entries)
    next.current = { row: list[0]?.id ?? 0 }
    setRows(list)
  }
  const offered = series.offered.filter(
    (entry) =>
      !rows.some(
        (row) => sameName(row, entry) && nameText(row.number) === nameText(entry.sequence ?? ''),
      ),
  )
  const lists = [
    { words: 'Use previous series ', entries: series.previous },
    { words: 'Use pinned series ', entries: series.pinned },
  ]
  return (
    <>
      <fieldset ref={group} className="owner-series" aria-describedby={problemId}>
        <legend>{label}</legend>
        {rows.map((row, index) => (
          <div key={row.id} className="owner-series-row">
            <label>
              Name
              <input
                type="text"
                dir="auto"
                data-row={row.id}
                value={row.name}
                autoComplete="off"
                aria-label={`Name, series ${String(index + 1)}`}
                aria-invalid={invalid && !numberWrong ? true : undefined}
                onChange={(event) => change(row.id, { name: event.target.value })}
              />
            </label>
            <label>
              Number (optional)
              <input
                type="text"
                dir="auto"
                value={row.number}
                autoComplete="off"
                aria-label={`Number (optional), series ${String(index + 1)}`}
                aria-invalid={
                  invalid && longNumber(row.number, series.maxNumberBytes) ? true : undefined
                }
                onChange={(event) => change(row.id, { number: event.target.value })}
              />
            </label>
            <button
              type="button"
              aria-label={`Remove series ${String(index + 1)}${row.name ? `, ${row.name}` : ''}`}
              onClick={() => remove(row.id)}
            >
              Remove
            </button>
          </div>
        ))}
        <button ref={addButton} type="button" className="owner-series-add" onClick={add}>
          Add a series
        </button>
      </fieldset>
      {notice}
      {offered.length || lists.some(({ entries }) => entries) ? (
        <div className="owner-suggestions">
          {offered.map((entry) => (
            <button
              key={JSON.stringify([entry.name, entry.sequence])}
              type="button"
              onClick={() => take(entry)}
            >
              {/* One not in the form joins it; one that is takes its number. */}
              {rows.some((row) => sameName(row, entry)) ? 'Use ' : 'Add '}
              <span className="owner-suggestion-value">
                “<bdi>{displayValue(entry)}</bdi>”
              </span>
            </button>
          ))}
          {lists.map(({ words, entries }) =>
            entries ? (
              <button key={words} type="button" onClick={() => fill(entries)}>
                {words}
                <span className="owner-suggestion-value">
                  “<bdi>{displayValue(entries)}</bdi>”
                </span>
              </button>
            ) : null,
          )}
        </div>
      ) : null}
    </>
  )
}
