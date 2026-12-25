import { expect, it } from 'vitest'

import { fields, policyRepresentationGuidance } from '../src/policyFields'

it('offers every option the guidance explains, each by its own name', () => {
  const explained = Object.keys(policyRepresentationGuidance).sort()

  expect(
    fields.flatMap((field) => field.options.map((option) => `${field.key}:${option}`)).sort(),
  ).toEqual(explained)
  expect(
    fields
      .flatMap((field) => Object.keys(field.optionLabels).map((option) => `${field.key}:${option}`))
      .sort(),
  ).toEqual(explained)
})
