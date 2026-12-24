// Media health names the files beside the audio that were set aside, and why,
// one entry per reason after the media's own observations (#1795).

import { render, screen, within } from '@testing-library/react'
import { describe, expect, it } from 'vitest'

import type { SidecarSetAsideView } from '../src/api/http'
import { MediaHealth } from '../src/components/MediaHealth'

const entry = (code: SidecarSetAsideView['code'], files: string[]): SidecarSetAsideView =>
  code === 'sidecars_disagree' ? { code, field: 'series', files } : { code, field: null, files }

const entries = (setAside: SidecarSetAsideView[]) => {
  render(<MediaHealth observations={[]} setAside={setAside} />)
  const section = screen.getByRole('region', { name: 'Media health' })
  return within(section)
    .getAllByRole('listitem')
    .map((item) => [
      item.querySelector('strong')?.textContent,
      item.querySelector('p')?.textContent,
    ])
}

describe('MediaHealth set-aside files', () => {
  it('says why one file was set aside, for every reason', () => {
    expect(
      entries([
        entry('target_record', ['metadata.json']),
        entry('shared_folder', ['Shared.nfo']),
        entry('other_file', ['Book.cue']),
        entry('other_book', ['Interview.nfo']),
        entry('initials_spelling', ['R F Halloway.opf']),
        entry('collection', ['Box set.opf']),
        entry('other_edition', ['Book.metadata.json']),
        entry('sidecars_disagree', ['Book.nfo']),
      ]),
    ).toEqual([
      [
        'metadata.json',
        "This is Audiobookshelf's copy of its own record for this audiobook, so nothing was taken from it.",
      ],
      [
        'Shared.nfo',
        'Set aside because Audiobookshelf does not list every audio or ebook file in this folder as part of this audiobook.',
      ],
      [
        'Book.cue',
        'Set aside because this CUE sheet names an audio file that is not part of this audiobook.',
      ],
      [
        'Interview.nfo',
        "Set aside because it does not give both this audiobook's title and one of its authors or narrators.",
      ],
      [
        'R F Halloway.opf',
        "Set aside because its authors or narrators differ from this audiobook's only in how initials are written, such as R.F. and R. F.",
      ],
      ['Box set.opf', 'Set aside because it describes a collection this audiobook is part of.'],
      [
        'Book.metadata.json',
        'Its ASIN is not one the audio is tagged with, so its ASIN, narrators, performance and language were not taken from it.',
      ],
      // A dispute always has two files; one is read in the two-file form.
      ['Book.nfo', 'These files give different values for series, so it was taken from neither.'],
    ])
  })

  it('names several files in one entry and says why in the plural', () => {
    const two = ['A.opf', 'B.opf']
    expect(
      entries([
        entry('target_record', ['metadata.abs', 'metadata.json']),
        entry('shared_folder', two),
        entry('other_file', ['A.cue', 'B.cue']),
        entry('other_book', two),
        entry('initials_spelling', two),
        entry('collection', two),
        entry('other_edition', ['A.metadata.json', 'B.metadata.json']),
        entry('sidecars_disagree', ['A.nfo', 'A.opf', 'B.opf']),
      ]),
    ).toEqual([
      [
        'metadata.abs and metadata.json',
        "These are Audiobookshelf's copies of its own record for this audiobook, so nothing was taken from them.",
      ],
      [
        'A.opf and B.opf',
        'Set aside because Audiobookshelf does not list every audio or ebook file in this folder as part of this audiobook.',
      ],
      [
        'A.cue and B.cue',
        'Set aside because each CUE sheet names an audio file that is not part of this audiobook.',
      ],
      [
        'A.opf and B.opf',
        "Set aside because none of them gives both this audiobook's title and one of its authors or narrators.",
      ],
      [
        'A.opf and B.opf',
        "Set aside because their authors or narrators differ from this audiobook's only in how initials are written, such as R.F. and R. F.",
      ],
      [
        'A.opf and B.opf',
        'Set aside because each describes a collection this audiobook is part of.',
      ],
      [
        'A.metadata.json and B.metadata.json',
        'Their ASINs are not ones the audio is tagged with, so their ASIN, narrators, performance and language were not taken from them.',
      ],
      [
        'A.nfo, A.opf, and B.opf',
        'These files give different values for series, so it was taken from none of them.',
      ],
    ])
  })

  it('lists the set-aside files after what is wrong with the media itself', () => {
    render(
      <MediaHealth
        observations={[
          {
            bound: 'The declared track sequence runs without a hole.',
            cited: ['track 1 declares sequence 1'],
            expected: null,
            kind: 'track_sequence_gap',
            observed: null,
            tracks: [1, 2],
          },
        ]}
        setAside={[entry('collection', ['Box set.opf'])]}
      />,
    )
    const items = within(screen.getByRole('region', { name: 'Media health' })).getAllByRole(
      'listitem',
    )
    expect(items.map((item) => item.querySelector('strong')?.textContent)).toEqual([
      'A track is missing from the sequence',
      'Box set.opf',
    ])
  })
})
