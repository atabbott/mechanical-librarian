import type { SubmitEventHandler } from 'react'
import type { LibrarySearch } from '../api/http'
import { attentionReason, type AttentionScope } from '../attentionQueue'
import { destinationLabel, destinationLabels } from '../labels'
import { queryWorkClass, useRequiredQuery } from '../queryWork'
import { useReviewContext } from '../router'
import type { AttentionQueueItem } from './AttentionRail'

/** Scope controls own their vocabulary read, mounted only with the queue. */
export const AttentionFilters = ({
  search,
  loadedItems,
  queryText,
  runSearch,
  submitSearch,
  changeFilter,
  clearSearch,
}: {
  search: LibrarySearch
  loadedItems: readonly AttentionQueueItem[]
  queryText: string
  runSearch: (value: string) => void
  submitSearch: SubmitEventHandler<HTMLFormElement>
  changeFilter: (key: keyof AttentionScope, value: string) => void
  clearSearch: () => void
}) => {
  const { http } = useReviewContext()
  const progress = useRequiredQuery({
    queryKey: ['library', 'progress'],
    queryFn: (context) => http.getLibraryProgress(context.signal, queryWorkClass(context)),
    enabled: search.attention === 'open',
    retry: false,
  })
  const activeCount = [
    search.attentionLibrary,
    search.attentionField,
    search.attentionReason,
  ].filter(Boolean).length
  return (
    <form role="search" className="attention-filters" onSubmit={submitSearch}>
      <label>
        Search
        <input
          type="search"
          value={queryText}
          onChange={(event) => runSearch(event.target.value)}
          onKeyDown={(event) => {
            // Escape clears typed text first; in an empty box it closes the
            // queue, as it does from anywhere else in it.
            if (event.key !== 'Escape' || !queryText) return
            event.stopPropagation()
            if (event.nativeEvent.isComposing) return
            event.preventDefault()
            runSearch('')
          }}
        />
      </label>
      <details className="attention-filter-disclosure">
        <summary>Filters{activeCount ? ` ${String(activeCount)}` : ''}</summary>
        <div className="attention-filter-fields">
          {(
            [
              [
                'attentionLibrary',
                'Library',
                'All libraries',
                [
                  ...new Map([
                    ...(progress.data?.libraries.map(
                      (item) => [item.library, item.libraryDisplayName] as const,
                    ) ?? []),
                    ...loadedItems.map(
                      (item) => [item.library, item.libraryDisplayName ?? item.library] as const,
                    ),
                  ]).entries(),
                ],
              ],
              ['attentionField', 'Field', 'All fields', Object.entries(destinationLabels)],
              [
                'attentionReason',
                'Reason',
                'All reasons',
                [...new Set(loadedItems.map(attentionReason))].map((value) => [value, value]),
              ],
            ] as const
          ).map(([key, label, all, options]) => (
            <div key={key}>
              <label htmlFor={`attention-${key}`}>{label}</label>
              <select
                id={`attention-${key}`}
                value={search[key] ?? ''}
                onChange={(event) => changeFilter(key, event.target.value)}
              >
                <option value="">{all}</option>
                {search[key] && !options.some(([value]) => value === search[key]) ? (
                  <option value={search[key]}>
                    {key === 'attentionField'
                      ? destinationLabel(search[key] as AttentionQueueItem['destination'])
                      : search[key]}
                  </option>
                ) : null}
                {options.map(([value, label]) => (
                  <option key={value} value={value}>
                    {label}
                  </option>
                ))}
              </select>
            </div>
          ))}
        </div>
      </details>
      {search.q || search.attentionLibrary || search.attentionField || search.attentionReason ? (
        <button type="button" onClick={clearSearch}>
          Clear filters
        </button>
      ) : null}
    </form>
  )
}
