import { describe, expect, it } from 'vitest'

import { clone, rebaseSettings } from '../src/settingsDraft'
import type { Document } from '../src/settingsDraft'
import { document as saved } from './settingsFixtures'

const document = clone(saved)

const edited = (change: (value: Document) => void, from: Document = document) => {
  const value = clone(from)
  change(value)
  return value
}
const source = (value: Document, name: string) => {
  const found = value.providers.find((item) => item.name === name)
  if (!found) throw new Error(`the settings hold no source ${name}`)
  return found
}
const library = (value: Document) => {
  const found = value.libraries[0]
  if (!found) throw new Error('the settings hold no library')
  return found
}
const turnOff = (value: Document) => {
  Object.assign(source(value, 'hardcover'), { cover_enabled: false, enabled: false })
  library(value).provider_connections = library(value).provider_connections.filter(
    (name) => name !== 'hardcover',
  )
}

// The server refuses a library that uses a source that is off, a source that
// is off with its covers on, and sources out of order (#2528).
describe('edits rebased onto newer saved settings', () => {
  it('leaves a source turned off here out of a library changed elsewhere', () => {
    const latest = edited((value) => {
      library(value).provider_connections = ['hardcover', 'open-library']
    })

    const [merged, conflicts] = rebaseSettings(document, edited(turnOff), latest)

    expect(source(merged, 'hardcover').enabled).toBe(false)
    expect(library(merged).provider_connections).toEqual(['open-library'])
    expect(conflicts).toBe(1)
  })

  it('counts a library edit that used a source turned off elsewhere', () => {
    const base = edited((value) => {
      library(value).provider_connections = []
    })
    const draft = edited((value) => {
      library(value).provider_connections = ['hardcover']
    }, base)

    const [merged, conflicts] = rebaseSettings(base, draft, edited(turnOff, base))

    expect(library(merged).provider_connections).toEqual([])
    expect(conflicts).toBe(1)
  })

  it.each([
    { case: 'off here', here: false, conflicts: 0 },
    { case: 'off elsewhere', here: true, conflicts: 1 },
  ])('adds no covers from a source turned $case', ({ here, conflicts }) => {
    const base = edited((value) => {
      source(value, 'hardcover').cover_enabled = false
    })
    const covers = edited((value) => {
      source(value, 'hardcover').cover_enabled = true
    }, base)
    const off = edited(turnOff, base)

    const [merged, count] = rebaseSettings(base, here ? covers : off, here ? off : covers)

    expect(source(merged, 'hardcover')).toMatchObject({ cover_enabled: false, enabled: false })
    expect(count).toBe(conflicts)
  })

  it('keeps sources added in both places in the saved order', () => {
    const add = (name: string) =>
      edited((value) => {
        value.providers.push({ adapter: 'inventaire', cover_enabled: false, enabled: true, name })
        value.providers.sort((left, right) => left.name.localeCompare(right.name))
      })

    const [merged, conflicts] = rebaseSettings(document, add('a-source'), add('b-source'))

    expect(merged.providers.map((item) => item.name)).toEqual([
      'a-source',
      'b-source',
      'hardcover',
      'open-library',
    ])
    expect(conflicts).toBe(0)
  })

  it('leaves settings that already fit together as the merge made them', () => {
    const draft = edited((value) => {
      library(value).provider_connections = ['hardcover', 'open-library']
    })
    const latest = edited((value) => {
      value.reduced_motion = 'always_reduced'
    })

    expect(rebaseSettings(document, draft, latest)).toEqual([
      { ...draft, reduced_motion: 'always_reduced' },
      0,
    ])
  })
})
