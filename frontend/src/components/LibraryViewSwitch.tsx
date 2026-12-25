import { useNavigate } from '@tanstack/react-router'

import { SegmentedControl } from './SegmentedControl'

// Library's Works | Covers | Duplicates | Names switch (#1633, #1342, #1522), beside each view's heading. Each view
// keeps its own search, so switching starts the other view at its default, and
// focus moves to the view that replaced the page.
export function LibraryViewSwitch({ view }: { view: 'works' | 'covers' | 'duplicates' | 'names' }) {
  const navigate = useNavigate({ from: '/library' })
  return (
    <div className="library-view-switch">
      <SegmentedControl
        label="Library views"
        value={view}
        options={[
          { value: 'works', label: 'Works' },
          { value: 'covers', label: 'Covers' },
          { value: 'duplicates', label: 'Duplicates' },
          { value: 'names', label: 'Names' },
        ]}
        onChange={(next) =>
          void navigate({
            search:
              next === 'covers'
                ? { lens: 'all', view: 'covers', tab: 'decide' }
                : next === 'duplicates' || next === 'names'
                  ? { lens: 'all', view: next }
                  : { lens: 'all' },
          }).then(() =>
            requestAnimationFrame(() =>
              document
                .querySelector<HTMLElement>('main [data-route-focus]')
                ?.focus({ preventScroll: true }),
            ),
          )
        }
      />
    </div>
  )
}
