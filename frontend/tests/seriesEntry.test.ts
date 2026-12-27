import { describe, expect, it } from 'vitest'

import { storedSeries, typedSeries } from '../src/seriesEntry'

const one = (name: string, sequence: string | null = null) => ({ name, sequence })

// Series the book has come first, as the library orders and spells them (#2110).
describe('the list Audiobookshelf leaves', () => {
  it.each([
    ['keeps the library’s order', [one('B'), one('A')], [one('A'), one('B')], [one('A'), one('B')]],
    ['puts new series last', [one('New'), one('A', '2')], [one('A')], [one('A', '2'), one('New')]],
    ['keeps the library’s capitals', [one('port tales')], [one('Port Tales')], [one('Port Tales')]],
    // Audiobookshelf reads other spacing or marks as another series.
    ['takes corrected spacing', [one('A B')], [one('A  B')], [one('A B')]],
    [
      'takes a name without its invisible mark',
      [one('Ali Reza')],
      [one('Ali Re\u200Cza')],
      [one('Ali Reza')],
    ],
    [
      'tells two held names that read alike apart',
      [one('Ali Reza')],
      [one('Ali Re\u200Cza'), one('Ali Reza')],
      [one('Ali Reza')],
    ],
    ['takes any list on an empty field', [one('B'), one('A')], null, [one('B'), one('A')]],
  ])('%s', (_, typed, current, stored) => {
    expect(storedSeries(typed, current)).toEqual(stored)
  })
})

describe('the rows as typed', () => {
  const rows = (...values: [string, string][]) =>
    values.map(([name, number], id) => ({ id, name, number }))
  it('tidies typed text and leaves out blank rows', () => {
    expect(typedSeries(rows(['  Port   Tales ', ' 2 '], [' ', ''], ['Quay', ' ']), [])).toEqual([
      one('Port Tales', '2'),
      one('Quay'),
    ])
  })
  it('leaves a listed name and number as they were given', () => {
    const listed = one('Ali  Re\u200Cza', '1  a')
    expect(typedSeries(rows([listed.name, listed.sequence ?? '']), [listed])).toEqual([listed])
  })
})
