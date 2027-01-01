import { describe, expect, it } from 'vitest'

import type { SettingsView } from '../src/api/http'
import {
  clone,
  describeChanges,
  languageChoices,
  newProvider,
  numberFields,
  numberWords,
  rebaseSettings,
  sectionLabel,
  sectionOf,
  servesLibrary,
  switchSource,
  tickSource,
  validationErrors,
} from '../src/settingsDraft'
import type { Document, SecretWrite } from '../src/settingsDraft'
import { document as saved, view } from './settingsFixtures'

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
  // Unset, an optional value has no key at all (#2876).
  const addressed = (address: string | null, endpoint = 'https://library.example.invalid') =>
    edited((value) => {
      for (const connection of value.connections) {
        connection.endpoint = endpoint
        if (address) connection.browser_address = address
        else delete connection.browser_address
      }
    })
  const moved = 'https://moved.example.invalid'
  it.each([
    ['cleared here, the endpoint changed elsewhere', null, addressed('old', moved), null, 0],
    ['cleared here, changed elsewhere', null, addressed('new'), 'new', 1],
    ['cleared here and elsewhere', null, addressed(null), null, 0],
    ['changed here, cleared elsewhere', 'mine', addressed(null), null, 1],
    ['untouched here, cleared elsewhere', 'old', addressed(null), null, 0],
  ])('keeps a browser address right when %s', (_, here, latest, expected, conflicts) => {
    const [merged, count] = rebaseSettings(addressed('old'), addressed(here), latest)
    expect(merged.connections).toEqual(
      addressed(expected, latest.connections[0]?.endpoint).connections,
    )
    expect(merged.connections.some((connection) => 'browser_address' in connection)).toBe(
      expected !== null,
    )
    expect(count).toBe(conflicts)
  })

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

  it.each([
    { case: 'untouched here', email: 'owner@example.invalid', conflicts: 0 },
    { case: 'edited here', email: 'new@example.invalid', conflicts: 1 },
  ])('leaves out a source removed elsewhere and $case', ({ email, conflicts }) => {
    const draft = edited((value) => {
      value.reduced_motion = 'always_reduced'
      Object.assign(source(value, 'open-library'), { contact_email: email })
    })
    const latest = edited((value) => {
      value.providers = value.providers.filter((item) => item.name !== 'open-library')
    })

    expect(rebaseSettings(document, draft, latest)).toEqual([
      { ...latest, reduced_motion: 'always_reduced' },
      conflicts,
    ])
  })

  it('counts a language list changed in both places as one edit, and keeps the saved list', () => {
    const base = edited((value) => {
      library(value).languages = ['de']
    })
    const draft = edited((value) => {
      library(value).languages = ['de', 'en', 'fr']
    }, base)
    const latest = edited((value) => {
      library(value).languages = []
    }, base)

    expect(rebaseSettings(base, draft, latest)).toEqual([latest, 1])
  })
})

const numberField = (fieldId: string) => {
  const found = numberFields.find((field) => field.fieldId === fieldId)
  if (!found) throw new Error(`the settings show no number ${fieldId}`)
  return found
}
const secret = (
  fieldId: string,
  operation: SecretWrite['operation'],
  value?: string,
): Record<string, SecretWrite> => ({
  [fieldId]: { field_id: fieldId, operation, ...(value === undefined ? {} : { value }) },
})
const withKeys = (...configured: string[]): SettingsView => ({
  ...view(),
  secrets: configured.map((field_id) => ({ configured: true, field_id, indicator: null })),
})

describe('a number in words', () => {
  it.each([
    ['server.library_polling_interval_seconds', 60, '1 minute'],
    ['limits.timeout_seconds', 1, '1 second'],
    ['limits.audio_source_bytes', 1_073_741_824, `${(1024).toLocaleString()} MB (1 GB)`],
    ['limits.source_archive_bytes', 268_435_456, '256 MB'],
    // An emptied field reads as zero, with no smaller unit beside it.
    ['limits.source_archive_bytes', 0, '0 MB'],
    // The shortest decimal that reads back to 1,025 bytes has seven places.
    ['limits.source_archive_bytes', 1_025, '0.0009775 MB (1.001 KB)'],
  ])('reads %s at %d as %s', (fieldId, value, words) => {
    expect(numberWords(numberField(fieldId), value)).toBe(words)
  })

  it('keeps every size limit among the advanced settings', () => {
    expect(numberFields.filter((field) => field.advanced)).toEqual(
      numberFields.filter((field) => field.unit === 'MB'),
    )
  })
})

describe('what Save would refuse', () => {
  it.each([
    {
      case: 'the Audiobookshelf key was never set',
      keys: ['provider.hardcover.key'],
      secrets: {},
      refused: ['connection.home.key'],
    },
    {
      case: 'the missing Audiobookshelf key is typed here',
      keys: ['provider.hardcover.key'],
      secrets: secret('connection.home.key', 'set', 'typed-key'),
      refused: [],
    },
    {
      case: 'the key of a source that is on was never set',
      keys: ['connection.home.key'],
      secrets: {},
      refused: ['provider.hardcover.key'],
    },
    {
      case: 'the missing source key is typed here',
      keys: ['connection.home.key'],
      secrets: secret('provider.hardcover.key', 'set', 'typed-key'),
      refused: [],
    },
  ])('asks for a key exactly while one is missing: $case', ({ keys, secrets, refused }) => {
    const errors = validationErrors(document, secrets, withKeys(...keys))

    expect(errors.map((error) => error.fieldId)).toEqual(refused)
  })

  it('rejects a fractional request timeout within the numeric range', () => {
    const draft = edited((value) => {
      value.limits.timeout_seconds = 1.5
    })
    expect(
      validationErrors(draft, {}, withKeys('connection.home.key', 'provider.hardcover.key')),
    ).toMatchObject([{ fieldId: 'limits.timeout_seconds' }])
  })

  it('lists the problems in the order the sections are shown', () => {
    const draft = edited((value) => {
      value.limits.timeout_seconds = 0
      value.server.session_lifetime_seconds = 0
      Object.assign(source(value, 'open-library'), { contact_email: null })
      library(value).library_id = ''
    })

    expect(validationErrors(draft, {}, withKeys('provider.hardcover.key'))).toMatchObject([
      { fieldId: 'connection.home.key' },
      { fieldId: 'library.a-very_long-library-name.library_id' },
      { fieldId: 'provider.open-library.contact_email' },
      { fieldId: 'limits.timeout_seconds' },
      { fieldId: 'server.session_lifetime_seconds' },
    ])
  })
})

describe('the languages a library can add', () => {
  it('offers only languages the browser can name, by name', () => {
    const labels = languageChoices([]).map((option) => option.label)

    expect(labels).not.toHaveLength(0)
    expect(languageChoices([]).filter((option) => option.label === option.value)).toEqual([])
    expect(labels).toEqual([...labels].sort((left, right) => left.localeCompare(right)))
  })

  it('withholds a language listed for a numbered region', () => {
    const offered = languageChoices(['es-419']).map((option) => option.value)

    expect(offered).not.toContain('es')
    expect(offered).toContain('de')
  })
})

describe('a source as it is added', () => {
  it.each([
    ['hardcover', 'api_key', true],
    ['inventaire', 'none', true],
    ['itunes_search', 'none', true],
    ['google_books', 'api_key', false],
    ['audnexus', 'none', false],
    ['audiosilo', 'none', false],
  ] as const)('starts %s on, with covers where it has them', (adapter, credential, covers) => {
    const name = `${adapter}_source`

    expect(newProvider({ adapter, credential, label: 'A source', name })).toEqual({
      adapter,
      cover_enabled: covers,
      enabled: true,
      name,
    })
  })

  it.each([
    // [adapter, book, ebook, audiobook]
    ['audible_catalog', true, false, true],
    ['google_books', true, true, false],
    ['hardcover', true, true, true],
  ] as const)('serves the libraries that hold a kind %s is asked about', (adapter, ...serves) => {
    expect(
      (['book', 'ebook', 'audiobook'] as const).map((kind) => servesLibrary(adapter, kind)),
    ).toEqual(serves)
  })
})

describe('a source switched on or off', () => {
  // Three libraries, one of each kind, none using Open Library.
  const three = edited((value) => {
    const [first] = value.libraries
    if (!first) throw new Error('the settings hold no library')
    value.libraries = (['audiobook', 'book', 'ebook'] as const).map((kind) => ({
      ...first,
      name: kind,
      media_kind: kind,
      provider_connections: ['hardcover'],
    }))
    value.providers.push({
      adapter: 'inventaire',
      cover_enabled: false,
      enabled: false,
      name: 'inventaire',
    })
  })
  const uses = (value: Document) =>
    Object.fromEntries(value.libraries.map((item) => [item.name, item.provider_connections]))

  it('ticks every library it can serve when it is switched on, with its covers on', () => {
    const on = edited((value) => switchSource(value, 'inventaire', true), three)

    expect(source(on, 'inventaire')).toMatchObject({ enabled: true, cover_enabled: true })
    expect(uses(on)).toEqual({
      audiobook: ['hardcover'],
      book: ['hardcover', 'inventaire'],
      ebook: ['hardcover', 'inventaire'],
    })
  })

  it('puts a selected source in name order even when it comes first', () => {
    const book = library(
      edited((value) => {
        library(value).provider_connections = ['open-library']
      }),
    )
    tickSource(book, 'hardcover', true)
    expect(book.provider_connections).toEqual(['hardcover', 'open-library'])
  })

  it('leaves every library when it is switched off, and does not remember them', () => {
    const one = edited((value) => {
      switchSource(value, 'inventaire', true)
      const book = value.libraries.find((item) => item.name === 'book')
      if (book) tickSource(book, 'inventaire', false)
    }, three)
    const off = edited((value) => switchSource(value, 'inventaire', false), one)

    expect(source(off, 'inventaire')).toMatchObject({ enabled: false, cover_enabled: false })
    expect(uses(off)).toEqual(uses(three))
    expect(uses(edited((value) => switchSource(value, 'inventaire', true), off))).toMatchObject({
      book: ['hardcover', 'inventaire'],
    })
  })
})

describe('what the review says Save would change', () => {
  const title = 'Ebooks & Audiobooks: Collected Editions'
  const libraryField = (name: string) => `library.a-very_long-library-name.${name}`
  const addGoogleBooks = (value: Document) => {
    value.providers.push(
      newProvider({
        adapter: 'google_books',
        credential: 'api_key',
        label: 'Google Books',
        name: 'google-books',
      }),
    )
  }

  it('heads a change with the section that holds it', () => {
    expect(sectionLabel(sectionOf('provider.hardcover.key'))).toBe('Metadata sources')
  })

  it.each([
    {
      case: 'an added source',
      from: document,
      change: addGoogleBooks,
      changes: [
        {
          fieldId: 'provider.google-books.enabled',
          label: 'Google Books',
          before: 'Not added',
          after: 'Added, on',
        },
      ],
    },
    {
      case: 'a contact email',
      from: document,
      change: (value: Document) => {
        Object.assign(source(value, 'open-library'), { contact_email: 'new@example.invalid' })
      },
      changes: [
        {
          fieldId: 'provider.open-library.contact_email',
          label: 'Open Library contact email',
          before: 'owner@example.invalid',
          after: 'new@example.invalid',
        },
      ],
    },
    {
      case: 'one library source exchanged for another while a third is off',
      from: edited(addGoogleBooks),
      change: (value: Document) => {
        library(value).provider_connections = ['open-library']
      },
      changes: [
        {
          fieldId: libraryField('provider_connections'),
          label: `${title}: sources`,
          before: 'Hardcover',
          after: 'Open Library',
        },
      ],
    },
    {
      case: 'the first source of a library',
      from: edited((value) => {
        library(value).provider_connections = []
      }),
      change: (value: Document) => {
        library(value).provider_connections = ['hardcover']
      },
      changes: [
        {
          fieldId: libraryField('provider_connections'),
          label: `${title}: sources`,
          before: 'No sources',
          after: 'Hardcover',
        },
      ],
    },
    {
      case: 'diagnostic timings',
      from: document,
      change: (value: Document) => {
        value.server.diagnostic_timings_enabled = true
      },
      changes: [
        {
          fieldId: 'server.diagnostic_timings_enabled',
          label: 'Diagnostic timings',
          before: 'Off',
          after: 'On',
        },
      ],
    },
  ])('names $case', ({ from, change, changes }) => {
    expect(describeChanges(from, edited(change, from), {}, view())).toEqual(changes)
  })

  it('says a key that was never set will be set, whatever other keys are held', () => {
    expect(
      describeChanges(
        document,
        document,
        secret('provider.hardcover.key', 'set', 'typed-key'),
        withKeys('connection.home.key'),
      ),
    ).toEqual([
      {
        fieldId: 'provider.hardcover.key',
        label: 'Hardcover API key',
        before: 'Not configured',
        after: 'Will be set',
      },
    ])
  })

  it('says when a library lost one of its sources because the source was turned off', () => {
    const both = edited((value) => {
      library(value).provider_connections = ['hardcover', 'open-library']
    })

    expect(describeChanges(both, edited(turnOff, both), {}, view())).toContainEqual({
      fieldId: libraryField('provider_connections'),
      label: `${title}: sources (a source was turned off)`,
      before: 'Hardcover, Open Library',
      after: 'Open Library',
    })
  })

  it('lists the changes in the order the sections are shown', () => {
    const draft = edited((value) => {
      value.reduced_motion = 'always_reduced'
      value.limits.timeout_seconds = 10
      source(value, 'open-library').cover_enabled = false
      library(value).languages = ['it']
    })

    expect(
      describeChanges(document, draft, secret('connection.home.key', 'clear'), view()),
    ).toMatchObject([
      { fieldId: 'connection.home.key' },
      { fieldId: libraryField('languages') },
      { fieldId: 'provider.open-library.cover_enabled' },
      { fieldId: 'limits.timeout_seconds' },
      { fieldId: 'reduced_motion' },
    ])
  })
})

describe('the browser address', () => {
  it('is listed as a change, and an empty one reads Not set', () => {
    const changed = edited((value) => {
      for (const connection of value.connections)
        connection.browser_address = 'https://books.example.net'
    })
    const listed = (from: Document, to: Document) =>
      describeChanges(from, to, {}, view()).map(({ fieldId, label, before, after }) => [
        fieldId,
        label,
        before,
        after,
      ])
    const row = ['connection.home.browser_address', 'Browser address']
    expect(listed(document, changed)).toEqual([[...row, 'Not set', 'https://books.example.net']])
    expect(listed(changed, document)).toEqual([[...row, 'https://books.example.net', 'Not set']])
  })

  it('is no change once cleared and entered again as saved', () => {
    const address = 'https://books.example.net'
    const saved = edited((value) => {
      value.connections = value.connections.map((connection) => ({
        browser_address: address,
        ...connection,
      }))
    })
    const draft = structuredClone(saved)
    for (const connection of draft.connections) {
      delete connection.browser_address
      connection.browser_address = address
    }

    expect(describeChanges(saved, draft, {}, view())).toEqual([])
    expect(rebaseSettings(saved, draft, document)).toEqual([document, 0])
  })
})
