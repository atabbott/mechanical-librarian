import type { RefObject, SyntheticEvent } from 'react'

// The search box and pager of Library's list column, shared by Works and
// Duplicates (#2194) so the three Library views keep one look and one place
// for each control.

/** The list column's search box, with a clear button while it holds text. */
export function ListSearch({
  id,
  label,
  placeholder,
  value,
  onChange,
  onSubmit,
  inputRef,
}: {
  id: string
  /** The field's accessible name; the placeholder is only a hint. */
  label: string
  placeholder: string
  value: string
  onChange: (value: string) => void
  onSubmit: (event: SyntheticEvent<HTMLFormElement, SubmitEvent>) => void
  /** Where a Clear search outside the box returns focus. */
  inputRef: RefObject<HTMLInputElement | null>
}) {
  return (
    <form className="search library-search" role="search" onSubmit={onSubmit}>
      <label className="sr-only" htmlFor={id}>
        {label}
      </label>
      <div>
        <input
          ref={inputRef}
          id={id}
          name="q"
          type="search"
          dir="auto"
          maxLength={128}
          value={value}
          placeholder={placeholder}
          onChange={(event) => onChange(event.target.value)}
        />
        {value ? (
          <button
            type="button"
            aria-label="Clear search text"
            onClick={() => {
              onChange('')
              inputRef.current?.focus()
            }}
          >
            <span aria-hidden="true">×</span>
          </button>
        ) : null}
      </div>
    </form>
  )
}

/** One way to a neighbouring page: its move, and an optional early read on intent. */
export interface PagerMove {
  go: () => void
  intent?: (() => void) | undefined
}

/** Previous, the page number and Next; only the moves that exist are offered. */
export function ListPager({
  page,
  previous,
  next,
  busy = false,
}: {
  page: number
  previous?: PagerMove | undefined
  next?: PagerMove | undefined
  /** A read for this page is still on its way: the moves wait for it. */
  busy?: boolean
}) {
  return (
    <div className="library-pager" aria-busy={busy || undefined}>
      {previous ? (
        <button
          type="button"
          className="library-pager-previous"
          aria-disabled={busy || undefined}
          onClick={busy ? undefined : previous.go}
          onPointerEnter={previous.intent}
          onFocus={previous.intent}
        >
          ← <span className="library-pager-word">Previous</span>
        </button>
      ) : null}
      <span>Page {String(page)}</span>
      {next ? (
        <button
          type="button"
          className="library-pager-next"
          aria-disabled={busy || undefined}
          onClick={busy ? undefined : next.go}
          onPointerEnter={next.intent}
          onFocus={next.intent}
        >
          <span className="library-pager-word">Next</span> →
        </button>
      ) : null}
    </div>
  )
}
