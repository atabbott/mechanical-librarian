// Library and source values may hold invisible direction marks, kept as the
// library or a source spells them (ADR-0018). Each value is isolated in its
// own `<bdi>`, so a mark in one never moves the commas, words or punctuation
// around it, as RecordingIdentityBasis does for a searched title.
import { Fragment } from 'react'

/** Values joined by a separator, each one isolated: `A, B, C`. */
export function IsolatedList({
  values,
  separator = ', ',
}: {
  values: readonly string[]
  separator?: string
}) {
  return (
    <>
      {values.map((value, index) => (
        <Fragment key={index}>
          {index ? separator : null}
          <bdi>{value}</bdi>
        </Fragment>
      ))}
    </>
  )
}

/** Values in a sentence's list, each one isolated: `A, B and C`, as listPhrase writes it. */
export function IsolatedListPhrase({ values }: { values: readonly string[] }) {
  return (
    <>
      {new Intl.ListFormat('en', { type: 'conjunction' })
        .formatToParts(values)
        .map((part, index) =>
          part.type === 'element' ? (
            <bdi key={index}>{part.value}</bdi>
          ) : (
            <Fragment key={index}>{part.value}</Fragment>
          ),
        )}
    </>
  )
}

/**
 * A sentence written as text, such as an asked-again reason or a server
 * reason, with each value it quotes in “ and ” isolated inside the quotes.
 */
export function IsolatedQuotes({ text }: { text: string }) {
  const parts = text.split(/“([^”]*)”/u)
  if (parts.length === 1) return text
  return (
    <>
      {parts.map((part, index) =>
        index % 2 ? (
          <Fragment key={index}>
            “<bdi>{part}</bdi>”
          </Fragment>
        ) : (
          part
        ),
      )}
    </>
  )
}
