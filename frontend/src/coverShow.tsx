import { useNavigate } from '@tanstack/react-router'
import { useEffect } from 'react'

import type { CoversView as CoversPage, CoverWorkView } from './api/http'
import { Dropdown } from './components/Dropdown'
import { coverFaultCodes, coverFaultLabel } from './labels'
import { libraryRoute } from './router'

/** Whether a work's medium is an audiobook's, which the shape fault names. */
export const audioMedia = (kind: string) => ['m4b', 'm4a', 'mp3', 'audio'].includes(kind)

/** Whether Show keeps a switch: made under its taste profile version, or by its rule. */
export const showKeeps = (work: CoverWorkView, show: string) =>
  show.startsWith('taste-')
    ? `taste-${String(work.switched?.taste?.version)}` === show
    : work.switched?.reason === show

/**
 * Switched's Show filter: its switches by the taste profile version or the
 * measured rule that made them; fills only under All (#1363 Q14, #1372 PR 5
 * E1). It is the address's `show`, so the server filters the whole list and
 * pages through what it keeps, and its options are the page's, over the
 * whole tab (#2383). `read` says the page on screen is the one the address
 * names, not the last one's while it reads; `open` is the row open now.
 */
export function useSwitchedShow(
  page: CoversPage | undefined,
  read: boolean,
  open: CoverWorkView | undefined,
) {
  const search = libraryRoute.useSearch()
  const navigate = useNavigate({ from: '/library' })
  const versions = (page?.show_options?.versions ?? []).map((version) => ({
    value: `taste-${String(version)}`,
    label: `Taste profile version\u00a0${String(version)}`,
  }))
  const faults = coverFaultCodes.flatMap((code) => {
    const reason = page?.show_options?.reasons.find((option) => option.reason === code)
    const label = reason ? coverFaultLabel(code, audioMedia(reason.media_kind)) : null
    return label === null ? [] : [{ value: code, label }]
  })
  const options = [...versions, ...faults]
  // A new Show starts at the first page. A Show that leaves out the open row
  // closes it (#2194).
  const choose = (value: string, replace = false) =>
    void navigate({
      replace,
      resetScroll: false,
      search: (current) => {
        const next = { ...current }
        delete next.cursor
        if (value === 'all') delete next.show
        else next.show = value
        if (value !== 'all' && !(open && showKeeps(open, value))) delete next.cover
        return next
      },
    })
  // A Show the options no longer hold, its last switch answered, is All
  // again, so the menu never says All over a filtered list.
  const stale =
    read && search.show !== undefined && !options.some((option) => option.value === search.show)
  useEffect(() => {
    if (stale) choose('all', true)
  })
  const control = options.length ? (
    <div className="covers-show">
      <span aria-hidden="true">Show</span>
      <Dropdown
        ariaLabel="Show"
        compact
        value={stale ? 'all' : (search.show ?? 'all')}
        options={[{ value: 'all', label: 'All' }, ...options]}
        onChange={(value) => choose(value)}
      />
    </div>
  ) : null
  return { control }
}
