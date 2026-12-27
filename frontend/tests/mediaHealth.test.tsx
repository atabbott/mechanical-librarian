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
        'Not used because Audiobookshelf writes it from its own record of this audiobook.',
      ],
      [
        'Shared.nfo',
        'Not used because Audiobookshelf does not list every audio or ebook file in this folder as part of this audiobook.',
      ],
      [
        'Book.cue',
        'Not used because the file name this CUE sheet gives does not match an audio file in this audiobook.',
      ],
      [
        'Interview.nfo',
        'Not used because it does not give both this audiobook’s title and one of its authors or narrators.',
      ],
      [
        'R F Halloway.opf',
        'Not used because its authors or narrators differ from this audiobook’s only in how initials are spaced or dotted.',
      ],
      ['Box set.opf', 'Not used because it describes a collection that includes this audiobook.'],
      [
        'Book.metadata.json',
        'Its ASIN is not in the audio files’ tags, so its ASIN, narrators, performance and language were not used.',
      ],
      // A dispute always has two files; one is read in the two-file form.
      ['Book.nfo', 'The two files disagree on the series, so neither file’s value was used.'],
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
        'Not used because Audiobookshelf writes them from its own record of this audiobook.',
      ],
      [
        'A.opf and B.opf',
        'Not used because Audiobookshelf does not list every audio or ebook file in this folder as part of this audiobook.',
      ],
      [
        'A.cue and B.cue',
        'Not used because the file name each CUE sheet gives does not match an audio file in this audiobook.',
      ],
      [
        'A.opf and B.opf',
        'Not used because none of them gives both this audiobook’s title and one of its authors or narrators.',
      ],
      [
        'A.opf and B.opf',
        'Not used because their authors or narrators differ from this audiobook’s only in how initials are spaced or dotted.',
      ],
      [
        'A.opf and B.opf',
        'Not used because each describes a collection that includes this audiobook.',
      ],
      [
        'A.metadata.json and B.metadata.json',
        'Their ASINs are not in the audio files’ tags, so their ASINs, narrators, performance and language were not used.',
      ],
      [
        'A.nfo, A.opf, and B.opf',
        'These files disagree on the series, so no file’s value was used.',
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

  it.each(['single_file', 'embedded_concatenated', 'per_track'])(
    'names the recording’s own chapters as local evidence, never as %s',
    (composition) => {
      render(
        <MediaHealth
          observations={[
            {
              bound: 'A recording an hour or longer carries more than one chapter.',
              cited: ['local_0a1b', composition, 'audible-product-B0SYNE7P1K'],
              expected: '12 chapters stated by the matched edition',
              kind: 'chapters_absent',
              observed: 'No chapters in 2 h of local audio',
              tracks: [],
            },
          ]}
        />,
      )
      expect(screen.getByText('Read from local evidence, Audible product B0SYNE7P1K')).toBeVisible()
    },
  )

  it('lets a long file name wrap after a full stop', () => {
    render(
      <MediaHealth
        observations={[]}
        setAside={[entry('other_book', ['Long name.metadata.json'])]}
      />,
    )
    const name = within(screen.getByRole('region', { name: 'Media health' })).getByText(
      (_, element) => element?.tagName === 'STRONG',
    )
    expect(name.textContent).toBe('Long name.metadata.json')
    expect(name.querySelectorAll('wbr')).toHaveLength(2)
  })

  it('keeps a short file name whole at its extension', () => {
    render(<MediaHealth observations={[]} setAside={[entry('other_book', ['Long name.cue'])]} />)
    const region = screen.getByRole('region', { name: 'Media health' })
    expect(region.querySelectorAll('wbr')).toHaveLength(0)
  })
})
