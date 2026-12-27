import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'

import { RunningBuild } from '../src/components/RunningBuild'

// The foot of Settings names what is running and links that build's own
// licence and source.

const repository = 'https://github.com/atabbott/mechanical-librarian'
const commit = '0123456789abcdef0123456789abcdef01234567'

describe('RunningBuild', () => {
  it.each([
    ['a release', { version: '1.0.0', commit }, 'Version 1.0.0'],
    ['a commit', { version: null, commit }, 'Unreleased build, commit 01234567'],
    ['neither', { version: null, commit: null }, 'Unreleased build'],
  ])('names %s', (_kind, build, shown) => {
    render(
      <RunningBuild
        running={{
          ...build,
          source_url: `${repository}/tree/ref`,
          licence_url: `${repository}/blob/ref/LICENSE`,
        }}
      />,
    )

    expect(screen.getByText(shown, { exact: true })).toBeVisible()
    expect(screen.getByRole('link', { name: 'AGPL-3.0-or-later licence' })).toHaveAttribute(
      'href',
      `${repository}/blob/ref/LICENSE`,
    )
    expect(screen.getByRole('link', { name: 'Source code' })).toHaveAttribute(
      'href',
      `${repository}/tree/ref`,
    )
  })
})
