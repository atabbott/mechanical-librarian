import { useEffect, useId, useRef, useState } from 'react'
import type { CSSProperties } from 'react'

import type { DuplicateGroup, DuplicateMember } from '../api/http'
import { formatRunningTime } from '../dates'
import { byAuthors, count, formatLabel, tierLabel } from '../duplicates'

// Library → Duplicates, the list beside one group's copies compared row by row
// (#1342, the owner's layout C). Keep choices and the selection live in the
// view's state only: nothing is stored or sent (docs/architecture/security.md,
// no browser storage).

const reasonCopy = (group: DuplicateGroup) => {
  switch (group.reason) {
    case 'added_first':
      return 'The files are identical. Recommended because Audiobookshelf added it first.'
    case 'identical_none':
      return 'The files are identical, so either copy can go.'
    case 'unread':
      // R1, pending the owner's approval.
      return 'Mechanical Librarian has not read every copy, so none is recommended.'
    case 'languages':
      return 'The copies are in different languages, so none is recommended.'
    case 'fullest_edition':
      return 'Recommended because it has the fullest edition details.'
    case 'format':
      // N4, pending the owner's approval.
      return `Recommended because ${formatLabel(group.format_reason ?? '')} is the preferred format.`
    case 'longer':
      return 'Recommended because it runs longer.'
    case 'larger':
      return 'Recommended because it is the larger file.'
    case 'tie':
      // N1, pending the owner's approval.
      return 'The details do not favour one copy, so none is recommended.'
  }
}
const copy = {
  selectAll: (n: number) => `Select all ${String(n)} with a copy to keep`,
  clear: 'Clear selection',
  chosen: (works: number, copies: number) =>
    `${count(works, 'work', 'works')}, ${count(copies, 'copy', 'copies')} to remove`,
  copyPaths: (n: number) => `Copy ${count(n, 'path', 'paths')}`,
  copied: (n: number) =>
    n === 1
      ? // N12, pending the owner's approval.
        'Copied 1 path. The copy to keep is not in the list.'
      : `Copied ${String(n)} paths, one per line. The copies to keep are not in the list.`,
  // N10, pending the owner's approval.
  notCopied: 'The browser did not allow copying. Select the paths below and copy them.',
  chooseFirst: 'Choose a copy to keep first',
  meta: (group: DuplicateGroup) =>
    `${byAuthors(group.authors)}. ${tierLabel[group.tier]}, ${String(group.members.length)} copies`,
  back: 'All duplicates',
  differsKey: 'Rows that differ between copies are marked.',
  copyPath: 'Copy path',
  copiedPath: 'Copied',
  // N11, pending the owner's approval.
  notCopiedPath: 'Not copied',
}

const sizeLabel = (bytes: number) => {
  const mb = Math.round(bytes / 100_000) / 10
  return `${mb < 10 ? mb.toFixed(1) : String(Math.round(bytes / 1_000_000))} MB`
}
// R1, pending the owner's approval: a fact of a copy never read is unknown,
// not absent.
const notRead = 'Not read'
// `report`: the row's value comes only from a copy's current report, so a
// copy not read has none to show and never makes the row differ.
const rows: { label: string; report?: true; value: (m: DuplicateMember) => string }[] = [
  { label: 'Library', value: (m) => m.library_display_name },
  {
    label: 'Format',
    value: (m) => `${formatLabel(m.format)}${m.tracks > 1 ? `, ${String(m.tracks)} files` : ''}`,
  },
  { label: 'Size', value: (m) => (m.size_bytes === null ? '' : sizeLabel(m.size_bytes)) },
  {
    label: 'Running time',
    report: true,
    value: (m) =>
      m.running_seconds === null ? '' : (formatRunningTime(String(m.running_seconds)) ?? ''),
  },
  { label: 'Narrator', report: true, value: (m) => m.narrators.join(', ') },
  { label: 'ISBN or ASIN', report: true, value: (m) => m.isbn ?? m.asin ?? '' },
  { label: 'Publisher', report: true, value: (m) => m.publisher ?? '' },
  { label: 'Year', report: true, value: (m) => m.year ?? '' },
  { label: 'Language', report: true, value: (m) => m.language ?? '' },
]

/** Copy text to the clipboard; false when the browser refused or has none. */
const writeClipboard = async (text: string) => {
  try {
    await navigator.clipboard.writeText(text)
    return true
  } catch {
    return false
  }
}

function CopyPath({ path }: { path: string }) {
  const [state, setState] = useState<'idle' | 'copied' | 'failed'>('idle')
  const code = useRef<HTMLElement>(null)
  return (
    <div className="dup-path">
      <code ref={code}>{path}</code>
      <button
        type="button"
        className="dup-copy-path"
        onClick={() =>
          void writeClipboard(path).then((ok) => {
            setState(ok ? 'copied' : 'failed')
            if (!ok && code.current) window.getSelection()?.selectAllChildren(code.current)
          })
        }
      >
        {state === 'copied'
          ? copy.copiedPath
          : state === 'failed'
            ? copy.notCopiedPath
            : copy.copyPath}
      </button>
    </div>
  )
}

function GroupHead({ group, headingId }: { group: DuplicateGroup; headingId: string }) {
  return (
    <div className="dup-group-head">
      <h2 id={headingId} tabIndex={-1}>
        {group.title} <span className="dup-author">by {byAuthors(group.authors)}</span>
      </h2>
      <span className="dup-tier" data-tier={group.tier}>
        {tierLabel[group.tier]}
      </span>
      <span className="dup-count">{group.members.length} copies</span>
    </div>
  )
}

function Detail(props: {
  group: DuplicateGroup
  keep: string | null
  onKeep: (member: string) => void
  onBack: () => void
  headingId: string
}) {
  const { group, keep } = props
  const id = useId()
  return (
    <section className="dup-detail" aria-labelledby={props.headingId}>
      <button type="button" className="dup-back" onClick={props.onBack}>
        {copy.back}
      </button>
      <GroupHead group={group} headingId={props.headingId} />
      <p className="dup-reason">{reasonCopy(group)}</p>
      <fieldset className="dup-keep-set">
        <legend className="sr-only">Keep</legend>
        <div className="dup-grid-scroll">
          <table
            className="dup-grid"
            style={{ '--dup-copies': String(group.members.length) } as CSSProperties}
          >
            <thead>
              <tr>
                <td />
                {group.members.map((m, i) => (
                  <th key={m.key} scope="col" className={m.key === keep ? 'is-keep' : undefined}>
                    <span id={`${id}-copy-${String(i)}`}>Copy {i + 1}</span>
                    <label className="dup-keep-choice">
                      <input
                        type="radio"
                        name={`keep-${group.key}`}
                        aria-labelledby={`${id}-copy-${String(i)} ${id}-keep-${String(i)}`}
                        checked={m.key === keep}
                        onChange={() => props.onKeep(m.key)}
                      />
                      <span id={`${id}-keep-${String(i)}`}>Keep</span>
                    </label>
                    {m.key === group.recommended ? (
                      <span className="dup-recommended">Recommended</span>
                    ) : null}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows
                .map((row) => ({
                  row,
                  // The copies whose value this row can state.
                  known: group.members.filter((m) => m.read || !row.report),
                }))
                .filter(({ row, known }) => known.some((m) => row.value(m)))
                .map(({ row, known }) => {
                  const values = group.members.map((m) =>
                    m.read || !row.report ? row.value(m) || 'None' : notRead,
                  )
                  const differs = new Set(known.map(row.value)).size > 1
                  return (
                    <tr key={row.label} className={differs ? 'differs' : undefined}>
                      <th scope="row">
                        {row.label}
                        {differs ? ' ' : null}
                        {differs ? <span className="dup-differs">differs</span> : null}
                      </th>
                      {values.map((value, i) => (
                        <td key={group.members[i]?.key}>{value}</td>
                      ))}
                    </tr>
                  )
                })}
              <tr>
                <th scope="row">Path</th>
                {group.members.map((m) => (
                  <td key={m.key}>
                    <CopyPath path={m.path} />
                  </td>
                ))}
              </tr>
            </tbody>
          </table>
        </div>
      </fieldset>
      <p className="dup-differs-key">{copy.differsKey}</p>
    </section>
  )
}

// A choice or selection holds only while the group has the same copies: the
// group's key names its members, so a changed set is a new key and starts over.
const members = (group: DuplicateGroup) => group.members.map((m) => m.key).join('\n')

/** Each group's Keep choice, with the copies it was made among. */
export type Keeps = Readonly<Record<string, { of: string; keep: string }>>
/** Each selected group, with the copies it was selected with. */
export type Picked = Readonly<Record<string, string>>
type Update<T> = (next: T | ((now: T) => T)) => void

export function DuplicatesCompare(props: {
  groups: readonly DuplicateGroup[]
  /** The group named in the address, when it is still listed. */
  open: string | undefined
  keeps: Keeps
  onKeeps: Update<Keeps>
  picked: Picked
  onPicked: Update<Picked>
  onOpen: (key: string) => void
  onBack: () => void
}) {
  const { groups, keeps, picked } = props
  const setKeeps = props.onKeeps
  const setPicked = props.onPicked
  const id = useId()
  const [copied, setCopied] = useState<{ text: string; ok: boolean } | null>(null)
  const buttons = useRef(new Map<string, HTMLButtonElement>())

  const keepOf = (g: DuplicateGroup) => {
    const chosen = keeps[g.key]
    return chosen?.of === members(g) ? chosen.keep : g.recommended
  }
  const isPicked = (g: DuplicateGroup) => picked[g.key] === members(g) && keepOf(g) !== null
  const eligible = groups.filter((g) => keepOf(g) !== null)
  const chosen = groups.filter(isPicked)
  const paths = chosen.flatMap((g) =>
    g.members.filter((m) => m.key !== keepOf(g)).map((m) => m.path),
  )
  const text = paths.join('\n')
  const allPicked = eligible.length > 0 && chosen.length === eligible.length
  const current = groups.find((g) => g.key === props.open) ?? groups[0]

  // Opening a group moves focus to its heading; leaving it, by "All
  // duplicates" or Back, returns focus to its button in the list.
  const shown = useRef(props.open)
  useEffect(() => {
    const before = shown.current
    shown.current = props.open
    if (before === props.open) return
    if (props.open !== undefined) document.getElementById(`${id}-detail`)?.focus()
    else if (before !== undefined) buttons.current.get(before)?.focus()
  }, [id, props.open])

  if (!current) return null
  return (
    <div className={`dup-compare${props.open === undefined ? '' : ' has-selection'}`}>
      <div className="dup-side">
        <div className="dup-batch" role="group" aria-label="Several works at once">
          {eligible.length ? (
            <div className="dup-batch-line">
              <button
                type="button"
                className="dup-select-all"
                onClick={() =>
                  setPicked(
                    allPicked
                      ? {}
                      : Object.fromEntries(eligible.map((g) => [g.key, members(g)] as const)),
                  )
                }
              >
                {allPicked ? copy.clear : copy.selectAll(eligible.length)}
              </button>
            </div>
          ) : null}
          {chosen.length ? (
            <div className="dup-batch-line">
              <span>{copy.chosen(chosen.length, paths.length)}</span>
              <button
                type="button"
                className="button-primary"
                onClick={() => void writeClipboard(text).then((ok) => setCopied({ text, ok }))}
              >
                {copy.copyPaths(paths.length)}
              </button>
            </div>
          ) : null}
          <p className="dup-batch-note" role="status" id={`${id}-copied`}>
            {copied?.text === text && chosen.length
              ? copied.ok
                ? copy.copied(paths.length)
                : copy.notCopied
              : null}
          </p>
          {copied?.text === text && chosen.length && !copied.ok ? (
            <textarea
              className="dup-paths"
              readOnly
              aria-labelledby={`${id}-copied`}
              rows={Math.min(paths.length, 8)}
              value={text}
            />
          ) : null}
        </div>
        <ol className="dup-list" aria-label="Works held more than once">
          {groups.map((g, i) => {
            const can = keepOf(g) !== null
            const why = `${id}-why-${String(i)}`
            return (
              <li key={g.key} className={g.key === current.key ? 'is-current' : undefined}>
                <input
                  type="checkbox"
                  aria-label={`Select ${g.title}`}
                  aria-describedby={can ? undefined : why}
                  checked={isPicked(g)}
                  disabled={!can}
                  onChange={() =>
                    setPicked((now) => {
                      const next = Object.entries(now).filter(([key]) => key !== g.key)
                      return Object.fromEntries(isPicked(g) ? next : [...next, [g.key, members(g)]])
                    })
                  }
                />
                <button
                  type="button"
                  ref={(node) => {
                    if (node) buttons.current.set(g.key, node)
                    else buttons.current.delete(g.key)
                  }}
                  aria-current={g.key === current.key ? 'true' : undefined}
                  onClick={() => props.onOpen(g.key)}
                >
                  <span className="dup-list-title">{g.title}</span>
                  <span className="dup-list-meta">{copy.meta(g)}</span>
                  {can ? null : (
                    <span className="dup-list-why" id={why}>
                      {copy.chooseFirst}
                    </span>
                  )}
                </button>
              </li>
            )
          })}
        </ol>
      </div>
      <Detail
        key={current.key}
        group={current}
        keep={keepOf(current)}
        onKeep={(member) =>
          setKeeps((now) => ({ ...now, [current.key]: { of: members(current), keep: member } }))
        }
        onBack={props.onBack}
        headingId={`${id}-detail`}
      />
    </div>
  )
}
