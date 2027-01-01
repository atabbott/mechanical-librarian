import { useNavigate } from '@tanstack/react-router'

import { SegmentedControl } from './SegmentedControl'

const views = [
  { value: 'works', label: 'Works' },
  { value: 'covers', label: 'Covers' },
  { value: 'duplicates', label: 'Duplicates' },
  { value: 'names', label: 'Names' },
  { value: 'genres', label: 'Genres' },
  { value: 'file_health', label: 'File health' },
] as const

type LibraryView = (typeof views)[number]['value']

// Desktop segments and the phone's native picker share routes and focus.
// Each view keeps its own search, so switching starts it at its default.
export function LibraryViewSwitch({ view }: { view: LibraryView }) {
  const navigate = useNavigate({ from: '/library' })
  const changeView = (next: LibraryView) => {
    if (next === view) return
    void navigate({
      search:
        next === 'covers'
          ? { lens: 'all', view: 'covers', tab: 'decide' }
          : next === 'works'
            ? { lens: 'all' }
            : { lens: 'all', view: next },
    }).then(() =>
      requestAnimationFrame(() =>
        document
          .querySelector<HTMLElement>('main [data-route-focus]')
          ?.focus({ preventScroll: true }),
      ),
    )
  }
  return (
    <div className="library-view-switch">
      <SegmentedControl label="Library views" value={view} options={views} onChange={changeView} />
      <label className="library-view-picker">
        <span>View</span>
        <select
          aria-label="Library view"
          value={view}
          onChange={(event) => {
            const next = views.find((option) => option.value === event.target.value)
            if (next) changeView(next.value)
          }}
        >
          {views.map((option) => (
            <option key={option.value} value={option.value}>
              {option.label}
            </option>
          ))}
        </select>
      </label>
    </div>
  )
}
