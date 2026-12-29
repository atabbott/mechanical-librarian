import { useNavigate } from '@tanstack/react-router'

import { SegmentedControl } from './SegmentedControl'

// Library's Works | Covers | Duplicates | Names | Genres | File health switch
// (#1633, #1342, #1522, #1347, #1343), beside each view's heading. Each view keeps its own search, so switching starts the other view at its default, and
// focus moves to the view that replaced the page.
export function LibraryViewSwitch({
  view,
}: {
  view: 'works' | 'covers' | 'duplicates' | 'names' | 'genres' | 'file_health'
}) {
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
          { value: 'genres', label: 'Genres' },
          { value: 'file_health', label: 'File health' },
        ]}
        onChange={(next) =>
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
      />
    </div>
  )
}
