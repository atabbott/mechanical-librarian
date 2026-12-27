import { describe, expect, it } from 'vitest'

import { storedSeries } from '../src/seriesEntry'

const one = (name: string, sequence: string | null = null) => ({ name, sequence })

// Series the book has come first, as the library orders and spells them (#2110).
describe('the list Audiobookshelf leaves', () => {
  it.each([
    ['keeps the library’s order', [one('B'), one('A')], [one('A'), one('B')], [one('A'), one('B')]],
    ['puts new series last', [one('New'), one('A', '2')], [one('A')], [one('A', '2'), one('New')]],
    ['keeps the library’s spelling', [one('a  b')], [one('A  B')], [one('A  B')]],
    [
      'keeps an invisible mark',
      [one('Ali Reza')],
      [one('Ali Re\u200Cza')],
      [one('Ali Re\u200Cza')],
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
