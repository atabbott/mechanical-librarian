import { useEffect, useId, useRef, useState } from 'react'
import type { CSSProperties, ReactNode } from 'react'

import type { DuplicateGroup, DuplicateMember, DuplicatesMatch } from '../api/http'
import { formatRunningTime } from '../dates'
import { ListPager } from '../components/ListControls'
import {
  byAuthors,
  copiesIn,
  count,
  DUPLICATES_PAGE_SIZE,
  foldersToMove,
  formatLabel,
  linksIn,
  members,
  storedFiles,
  tierLabel,
} from '../duplicates'

// Library → Duplicates, the list beside one group's copies compared row by row
// (#1342, the owner's layout C), in the Works frame with search and paging
// (#2194). Keep choices and the selection live in the view's state only:
// nothing is stored or sent (docs/architecture/security.md, no browser storage).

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
    case 'only_item':
      // #1344. The server gives it only to a group with one work.
      return 'The files are identical. Recommended because it is the only copy that is a work in Audiobookshelf.'
  }
}
// #1344, pending the owner's approval: a copy that is no work of its own,
// which can't be kept or compared, and the work whose file it holds.
const placementCopy: Record<Exclude<DuplicateMember['placement'], 'item'>, string> = {
  not_added: 'Not added to Audiobookshelf',
  inside_item: 'Extra file in a work',
}
// The copy it is the same file as, only when that copy is in the answer.
const sameAs = (placement: string, n: number | undefined) =>
  n === undefined ? `${placement}.` : `${placement}. Same file as Copy ${String(n)}.`
// A link is reported as a link, never as a copy (the owner's decision).
const linkCopy = (n: number) => `Link to the same file as Copy ${String(n)}.`
const freesNothing = 'Removing it frees no space.'
const isWork = (m: DuplicateMember) => m.placement === 'item'
// The report rows say nothing of a copy that is no work; the others do.
const fileRows = new Set(['Library', 'Format', 'Size'])
const copy = {
  selectPage: 'Select this page',
  // Every work in the result with a copy to keep, on every page (#2194).
  selectAll: (n: number) => `Select all ${String(n)}`,
  clear: 'Clear selection',
  selected: (works: number, elsewhere: number) =>
    `${count(works, 'work', 'works')} selected${elsewhere ? `, ${String(elsewhere)} of them on other pages` : ''}.`,
  noMatch: 'No works match this search.',
  clearSearch: 'Clear search',
  copyPaths: (n: number) => (n ? `Copy ${count(n, 'path', 'paths')}` : 'Copy paths'),
  leftOut: (n: number) =>
    n === 1
      ? '1 folder is not in the list, because moving it would also move a copy to keep. Look at the files in that folder yourself.'
      : `${String(n)} folders are not in the list, because moving them would also move a copy to keep. Look at the files in those folders yourself.`,
  noneToCopy: (n: number) =>
    n === 1
      ? 'No paths to copy, because moving the folder would also move a copy to keep. Look at the files in that folder yourself.'
      : `No paths to copy, because moving any of the ${String(n)} folders would also move a copy to keep. Look at the files in those folders yourself.`,
  copied: (n: number) =>
    n === 1
      ? // N12, pending the owner's approval.
        'Copied 1 path. The copy to keep is not in the list.'
      : `Copied ${String(n)} paths, one per line. The copies to keep are not in the list.`,
  // N10, pending the owner's approval.
  notCopied: 'The browser did not allow copying. Select the paths below and copy them.',
  chooseFirst: 'Choose a copy to keep first',
  meta: (group: DuplicateGroup) => (
    <>
      <bdi>{byAuthors(group.authors)}</bdi>
      {`. ${tierLabel[group.tier]}, ${copiesAndLinks(group)}`}
    </>
  ),
  // #1344: past the 50 files listed, which Copy paths leaves out too.
  // `links` of the files not shown are links (#1344).
  notShown: (n: number, links: number) => {
    const [one, many] =
      links === 0 ? ['copy', 'copies'] : links === n ? ['link', 'links'] : ['', 'copies and links']
    return n === 1
      ? `1 more ${one} is not shown, and its path is not copied.`
      : `${n.toLocaleString('en-US')} more ${many} are not shown, and their paths are not copied.`
  },
  back: 'All duplicates',
  differsKey: 'Rows that differ between copies are marked.',
  copyPath: 'Copy path',
  copiedPath: 'Copied',
  // N11, pending the owner's approval.
  notCopiedPath: 'Not copied',
}

const copiesAndLinks = (group: DuplicateGroup) => {
  const links = linksIn(group)
  return `${count(copiesIn(group), 'copy', 'copies')}${links ? `, ${count(links, 'link', 'links')}` : ''}`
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
// `differing`: the row is shown only when the works differ in it, as works
// of one file can in title and authors (#1344).
const rows: {
  label: string
  report?: true
  differing?: true
  value: (m: DuplicateMember) => string
}[] = [
  { label: 'Title', differing: true, value: (m) => m.title ?? '' },
  {
    label: 'Author',
    differing: true,
    value: (m) => (m.authors.length ? byAuthors(m.authors) : ''),
  },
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

function CopyPath({ path, busy, of }: { path: string; busy: boolean; of: string }) {
  const [state, setState] = useState<'idle' | 'copied' | 'failed'>('idle')
  const code = useRef<HTMLElement>(null)
  const id = useId()
  return (
    <div className="dup-path">
      <code ref={code}>{path}</code>
      <button
        type="button"
        id={id}
        // Named by its copy, so each column's button says whose path it is.
        aria-labelledby={`${id} ${of}`}
        className="dup-copy-path"
        aria-disabled={busy || undefined}
        onClick={
          busy
            ? undefined
            : () =>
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
        <bdi>{group.title}</bdi>{' '}
        <span className="dup-author">
          by <bdi>{byAuthors(group.authors)}</bdi>
        </span>
      </h2>
      <span className="dup-tier" data-tier={group.tier}>
        {tierLabel[group.tier]}
      </span>
      <span className="dup-count">{copiesAndLinks(group)}</span>
    </div>
  )
}

function Detail(props: {
  group: DuplicateGroup
  keep: string | null
  onKeep: (member: string) => void
  onBack: () => void
  headingId: string
  busy: boolean
}) {
  const { group, keep, busy } = props
  const id = useId()
  const number = new Map(group.members.map((m, i) => [m.key, i + 1]))
  const files = storedFiles(group)
  // In each stored file, the member to keep, or else the first, is the file;
  // the others are its links.
  const isLink = (m: DuplicateMember) => {
    const keys = files.get(m.key)
    if (keys === undefined) return false
    return m.key !== (keys.find((key) => key === keep) ?? keys[0])
  }
  return (
    <section className="dup-detail" aria-labelledby={props.headingId} aria-busy={busy || undefined}>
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
                    <span id={`${id}-copy-${String(i)}`}>
                      Copy {i + 1}
                      {isLink(m) ? ', a link' : null}
                    </span>
                    {m.placement === 'item' ? (
                      <label className="dup-keep-choice">
                        <input
                          type="radio"
                          name={`keep-${group.key}`}
                          aria-labelledby={`${id}-copy-${String(i)} ${id}-keep-${String(i)}`}
                          checked={m.key === keep}
                          aria-disabled={busy || undefined}
                          onChange={() => (busy ? undefined : props.onKeep(m.key))}
                        />
                        <span id={`${id}-keep-${String(i)}`}>Keep</span>
                      </label>
                    ) : (
                      <span className="dup-placement">
                        {m.link_to !== null && m.link_to === m.same_as
                          ? // A link says once that it is the same file.
                            `${placementCopy[m.placement]}.`
                          : sameAs(
                              placementCopy[m.placement],
                              m.same_as === null ? undefined : number.get(m.same_as),
                            )}
                      </span>
                    )}
                    {m.key === group.recommended ? (
                      <span className="dup-recommended">Recommended</span>
                    ) : null}
                    {m.link_to !== null && number.has(m.link_to) ? (
                      <span className="dup-link">
                        {linkCopy(number.get(m.link_to) ?? 0)}
                        {isLink(m) ? ` ${freesNothing}` : null}
                      </span>
                    ) : null}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows
                .map((row) => ({
                  row,
                  // The works whose value this row can state. A copy that is
                  // no work is never compared.
                  known: group.members.filter((m) => isWork(m) && (m.read || !row.report)),
                }))
                .filter(({ row, known }) =>
                  row.differing
                    ? new Set(known.map(row.value)).size > 1
                    : known.some((m) => row.value(m)) ||
                      (fileRows.has(row.label) && group.members.some((m) => row.value(m))),
                )
                .map(({ row, known }) => {
                  // A copy that is no work states its library, format and
                  // size, and nothing a report says.
                  const values = group.members.map((m) =>
                    !isWork(m)
                      ? fileRows.has(row.label)
                        ? row.value(m)
                        : ''
                      : m.read || !row.report
                        ? row.value(m) || 'None'
                        : notRead,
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
                        <td key={group.members[i]?.key}>
                          <bdi>{value}</bdi>
                        </td>
                      ))}
                    </tr>
                  )
                })}
              <tr>
                <th scope="row">Path</th>
                {group.members.map((m, i) => (
                  <td key={m.key}>
                    <CopyPath path={m.path} busy={busy} of={`${id}-copy-${String(i)}`} />
                  </td>
                ))}
              </tr>
            </tbody>
          </table>
        </div>
      </fieldset>
      {group.files_not_shown ? (
        <p className="dup-not-shown">
          {copy.notShown(group.files_not_shown, group.links_not_shown)}
        </p>
      ) : null}
      <p className="dup-differs-key">{copy.differsKey}</p>
    </section>
  )
}

// A group can be absent at another Match level without losing its copies.
export interface Choice {
  of: string
  match: DuplicatesMatch
}

/** Each group's Keep choice, with the copies it was made among. */
export type Keeps = Readonly<Record<string, Choice & { keep: string }>>
/** Each selected group, with the copies it was selected with. */
export type Picked = Readonly<Record<string, Choice>>
type Update<T> = (next: T | ((now: T) => T)) => void

export function DuplicatesCompare(props: {
  match: DuplicatesMatch
  /** The groups that match the search, in list order. */
  groups: readonly DuplicateGroup[]
  /** Every group of the result, those the search hides too. */
  all: readonly DuplicateGroup[]
  /** The group named in the address, when it is still listed. */
  open: string | undefined
  /** The group the address names, listed or not. Focus follows it alone, so
   * a search that hides the open group and lets it back moves nothing. */
  named: string | undefined
  /** What the list says when the chosen level finds no work held twice. */
  empty: string
  keeps: Keeps
  onKeeps: Update<Keeps>
  picked: Picked
  onPicked: Update<Picked>
  onOpen: (key: string) => void
  onBack: () => void
  /** The list column's heading, Match and search, above the selection. */
  head: ReactNode
  /** The page asked for, counted from 1; past the last it shows the last. */
  page: number
  onPage: (page: number) => Promise<void>
  /** A search names no work: its words, and the way to clear it. */
  searching: boolean
  onClearSearch: () => void
  /** Another level is reading, so these are the last one's groups: they stay
   * on screen and keep focus, and nothing acts on them (#2808). */
  busy: boolean
  /** What sits under the comparison: the summary and the notes. */
  below: ReactNode
}) {
  const { groups, keeps, picked, busy } = props
  const setKeeps = props.onKeeps
  const setPicked = props.onPicked
  const id = useId()
  const [copied, setCopied] = useState<{ text: string; ok: boolean } | null>(null)
  const buttons = useRef(new Map<string, HTMLButtonElement>())
  const pages = Math.max(1, Math.ceil(groups.length / DUPLICATES_PAGE_SIZE))
  const at = Math.min(Math.max(1, props.page), pages)
  const onPage = groups.slice((at - 1) * DUPLICATES_PAGE_SIZE, at * DUPLICATES_PAGE_SIZE)

  const keepOf = (g: DuplicateGroup) => {
    const chosen = keeps[g.key]
    return chosen?.of === members(g) ? chosen.keep : g.recommended
  }
  const isPicked = (g: DuplicateGroup) => picked[g.key]?.of === members(g) && keepOf(g) !== null
  // Select all and the count act on the whole result, every page included, so
  // a batch never leaves out a work the owner cannot see (#2194).
  const eligible = groups.filter((g) => keepOf(g) !== null)
  const pageEligible = onPage.filter((g) => keepOf(g) !== null)
  const chosen = groups.filter(isPicked)
  const elsewhere = chosen.filter((g) => !onPage.includes(g)).length
  // Every copy to keep in the result is protected: selected or not, and also
  // one of a work the search hides.
  const { paths, left } = foldersToMove(
    chosen.flatMap((g) => g.members.filter((m) => m.key !== keepOf(g)).map((m) => m.path)),
    props.all.flatMap((g) => g.members.filter((m) => m.key === keepOf(g)).map((m) => m.path)),
  )
  const cannotCopy = busy || !paths.length
  const text = paths.join('\n')
  const allPicked = eligible.length > 0 && chosen.length === eligible.length
  const pagePicked = pageEligible.length > 0 && pageEligible.every(isPicked)
  const current = groups.find((g) => g.key === props.open) ?? onPage[0]
  const pick = (list: readonly DuplicateGroup[], on: boolean) =>
    setPicked((now): Picked => {
      const keys = new Set(list.map((g) => g.key))
      const others = Object.entries(now).filter(([key]) => !keys.has(key))
      const added = on
        ? list.map((g) => [g.key, { of: members(g), match: props.match }] as const)
        : []
      return Object.fromEntries([...others, ...added])
    })

  // Opening a group moves focus to its heading; leaving it, by "All
  // duplicates" or Back, returns focus to its button in the list.
  // A page move starts the new page at its top with focus on its first work,
  // as Works' pager does; the button that moved may be gone. This runs once
  // the address has moved, after the router's own scroll handling (#2194).
  const side = useRef<HTMLElement>(null)
  const selectPage = useRef<HTMLInputElement>(null)
  const turn = (to: number) =>
    void props
      .onPage(to)
      .then(() => {
        if (side.current) side.current.scrollTop = 0
        side.current?.querySelector<HTMLButtonElement>('.dup-list button')?.focus()
      })
      // A move the router gives up leaves the page, and focus, where they were.
      .catch(() => undefined)

  const shown = useRef(props.named)
  useEffect(() => {
    const before = shown.current
    shown.current = props.named
    if (before === props.named) return
    if (props.named !== undefined) document.getElementById(`${id}-detail`)?.focus()
    else if (before !== undefined) buttons.current.get(before)?.focus()
  }, [id, props.named])

  return (
    <div
      className={`library-workspace dup-compare${props.open === undefined ? '' : ' has-selection'}`}
    >
      <section ref={side} className="library-works dup-side" aria-labelledby="dup-side-title">
        {props.head}
        {eligible.length ? (
          <div
            className="dup-select"
            role="group"
            aria-label="Several works at once"
            aria-busy={busy || undefined}
          >
            <label className="dup-select-page">
              <input
                ref={selectPage}
                type="checkbox"
                checked={pagePicked}
                disabled={!pageEligible.length}
                aria-disabled={busy || undefined}
                onChange={() => (busy ? undefined : pick(pageEligible, !pagePicked))}
              />
              <span>{copy.selectPage}</span>
            </label>
            <button
              type="button"
              className="dup-select-all"
              aria-disabled={busy || undefined}
              onClick={busy ? undefined : () => (allPicked ? setPicked({}) : pick(eligible, true))}
            >
              {allPicked ? copy.clear : copy.selectAll(eligible.length)}
            </button>
          </div>
        ) : null}
        {chosen.length ? (
          <div className="dup-batch" aria-busy={busy || undefined}>
            <p className="dup-batch-count" aria-live="polite">
              {copy.selected(chosen.length, elsewhere)}
            </p>
            <div className="dup-batch-line">
              <button
                type="button"
                className="button-primary"
                aria-disabled={cannotCopy || undefined}
                aria-describedby={left ? `${id}-left` : undefined}
                onClick={
                  cannotCopy
                    ? undefined
                    : () => void writeClipboard(text).then((ok) => setCopied({ text, ok }))
                }
              >
                {copy.copyPaths(paths.length)}
              </button>
              {allPicked ? null : (
                <button
                  type="button"
                  className="dup-clear"
                  aria-disabled={busy || undefined}
                  onClick={
                    busy
                      ? undefined
                      : () => {
                          setPicked({})
                          // The box and this button go; focus stays in the selection row.
                          selectPage.current?.focus()
                        }
                  }
                >
                  {copy.clear}
                </button>
              )}
            </div>
            <p className="dup-batch-left" id={`${id}-left`} aria-live="polite">
              {left ? (paths.length ? copy.leftOut(left) : copy.noneToCopy(left)) : null}
            </p>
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
        {groups.length ? (
          <ol
            className="dup-list"
            aria-label="Works held more than once"
            aria-busy={busy || undefined}
          >
            {onPage.map((g, i) => {
              const can = keepOf(g) !== null
              const why = `${id}-why-${String(i)}`
              return (
                <li key={g.key} className={g.key === current?.key ? 'is-current' : undefined}>
                  <input
                    type="checkbox"
                    aria-label={`Select ${g.title}`}
                    aria-describedby={can ? undefined : why}
                    checked={isPicked(g)}
                    disabled={!can}
                    aria-disabled={busy || undefined}
                    onChange={() => (busy ? undefined : pick([g], !isPicked(g)))}
                  />
                  <button
                    type="button"
                    ref={(node) => {
                      if (node) buttons.current.set(g.key, node)
                      else buttons.current.delete(g.key)
                    }}
                    aria-current={g.key === current?.key ? 'true' : undefined}
                    aria-disabled={busy || undefined}
                    onClick={busy ? undefined : () => props.onOpen(g.key)}
                  >
                    <span className="dup-list-title">
                      <bdi>{g.title}</bdi>
                    </span>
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
        ) : props.searching ? (
          <div className="empty-copy">
            <p>{copy.noMatch}</p>
            <button type="button" onClick={props.onClearSearch}>
              {copy.clearSearch}
            </button>
          </div>
        ) : (
          <p className="covers-empty">{props.empty}</p>
        )}
        {pages > 1 ? (
          <ListPager
            page={at}
            previous={at > 1 ? { go: () => turn(at - 1) } : undefined}
            next={at < pages ? { go: () => turn(at + 1) } : undefined}
            busy={busy}
          />
        ) : null}
      </section>
      <div className="workspace-detail">
        {current ? (
          <Detail
            key={current.key}
            group={current}
            keep={keepOf(current)}
            onKeep={(member) =>
              setKeeps((now) => {
                if (member === current.recommended) {
                  return Object.fromEntries(
                    Object.entries(now).filter(([key]) => key !== current.key),
                  )
                }
                return {
                  ...now,
                  [current.key]: { of: members(current), match: props.match, keep: member },
                }
              })
            }
            onBack={props.onBack}
            headingId={`${id}-detail`}
            busy={busy}
          />
        ) : null}
        {props.below}
      </div>
    </div>
  )
}
