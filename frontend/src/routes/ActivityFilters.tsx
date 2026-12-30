import type { ActivitySearch } from '../api/http'
import { Dropdown } from '../components/Dropdown'

const typeOptions = [
  { id: 'all', label: 'All' },
  { id: 'review', label: 'Your choices' },
  { id: 'metadata', label: 'Automatic choices' },
  { id: 'policy', label: 'Policy changes' },
  { id: 'safety', label: 'Holds and retries' },
] as const
export type ActivitySearchUpdate = Partial<Omit<ActivitySearch, 'q'>> & { q?: string | undefined }

export function ActivityFilters({
  search,
  queryText,
  changeQuery,
  changeSearch,
  clearFilters,
  filterNotice,
}: {
  search: ActivitySearch
  queryText: string
  changeQuery: (text: string) => void
  changeSearch: (next: ActivitySearchUpdate, focusKey?: string) => void
  clearFilters: () => void
  filterNotice: string
}) {
  return (
    <>
      <header className="cm-activity-ledger-heading">
        <div>
          <h2 id="activity-ledger-title" data-activity-focus="events" tabIndex={-1}>
            Events
          </h2>
        </div>
        <label className="cm-activity-range">
          <span>Date range</span>
          <Dropdown
            compact
            focusKey="date-range"
            ariaLabel="Activity date range"
            value={String(search.rangeDays)}
            options={[
              { value: '7', label: 'Last 7 days' },
              { value: '30', label: 'Last 30 days' },
              { value: '90', label: 'Last 90 days' },
            ]}
            onChange={(value) =>
              changeSearch(
                { rangeDays: Number(value) as ActivitySearch['rangeDays'] },
                'date-range',
              )
            }
          />
        </label>
      </header>
      <div className="cm-activity-tools">
        <label className="cm-activity-search">
          <span>Search activity</span>
          <input
            data-activity-focus="search"
            aria-label="Search activity"
            type="search"
            dir="auto"
            value={queryText}
            placeholder="Work, field or result"
            onChange={(event) => changeQuery(event.target.value)}
          />
        </label>
        {search.result === 'stopped' ? (
          <div className="cm-activity-stopped">
            <span>Stopped changes · Last {search.rangeDays} days</span>
            <button type="button" onClick={clearFilters}>
              Clear filter
            </button>
          </div>
        ) : (
          <div className="cm-activity-filters" role="group" aria-label="Filter activity by type">
            {typeOptions.map((item) => (
              <button
                data-activity-focus={`type-${item.id}`}
                key={item.id}
                aria-pressed={search.eventType === item.id}
                onClick={() => changeSearch({ eventType: item.id }, `type-${item.id}`)}
              >
                {item.label}
              </button>
            ))}
          </div>
        )}
      </div>
      <p className="cm-activity-filter-notice" role="status">
        {filterNotice}
      </p>
    </>
  )
}
