import type { DuplicateGroup, DuplicateMember, DuplicatesView } from '../src/api/http'

// Synthetic duplicate groups for Library → Duplicates (#1342), shaped as the
// owner's prototype: two same-file, two same-edition and two same-work groups.

export const member = (key: string, extra: Partial<DuplicateMember> = {}): DuplicateMember => ({
  key,
  library: 'books',
  library_display_name: 'Ebooks',
  format: 'epub',
  tracks: 1,
  size_bytes: 1_800_000,
  running_seconds: null,
  isbn: null,
  asin: null,
  publisher: null,
  year: null,
  language: 'English',
  narrators: [],
  path: `/books/${key}`,
  read: true,
  ...extra,
})
const audio = (key: string, extra: Partial<DuplicateMember> = {}) =>
  member(key, {
    library: 'audio',
    library_display_name: 'Audiobooks',
    format: 'm4b',
    size_bytes: 412_000_000,
    running_seconds: 42_120,
    ...extra,
  })
export const group = (
  key: string,
  title: string,
  extra: Partial<DuplicateGroup> & Pick<DuplicateGroup, 'members'>,
): DuplicateGroup => ({
  key,
  kind: 'ebook',
  title,
  authors: ['An Author'],
  tier: 'same_work',
  recommended: extra.members[0]?.key ?? null,
  reason: 'fullest_edition',
  format_reason: null,
  ...extra,
})

export const harbour = group('g1', 'Harbour of Glass', {
  kind: 'audiobook',
  authors: ['Ivo North'],
  tier: 'same_file',
  reason: 'added_first',
  members: [
    audio('g1a', {
      asin: 'B0C7XQ2M4K',
      narrators: ['Ruth Calder'],
      path: '/audiobooks/Ivo North/Harbour of Glass',
    }),
    audio('g1b', {
      asin: 'B0C7XQ2M4K',
      narrators: ['Ruth Calder'],
      path: '/audiobooks/_incoming/Harbour of Glass (1)',
    }),
  ],
})
export const saltRoad = group('g2', 'The Salt Road', {
  authors: ['Mara Venn'],
  tier: 'same_file',
  reason: 'added_first',
  members: [
    member('g2a', { path: '/books/Mara Venn/The Salt Road' }),
    member('g2b', { path: '/books/Downloads/The Salt Road' }),
  ],
})
export const lanterns = group('g3', 'A Field Guide to Lanterns', {
  authors: ['Petra Lund'],
  tier: 'same_edition',
  members: [
    member('g3a', {
      size_bytes: 6_400_000,
      isbn: '9780857521880',
      publisher: 'Larkspur',
      year: '2019',
      path: '/books/Petra Lund/A Field Guide to Lanterns',
    }),
    member('g3b', {
      size_bytes: 2_100_000,
      isbn: '9780857521880',
      path: '/books/Petra Lund/Field Guide to Lanterns, A',
    }),
    member('g3c', {
      format: 'azw3',
      size_bytes: 3_000_000,
      path: '/books/Kindle/A Field Guide to Lanterns',
    }),
  ],
})
export const orchard = group('g4', 'Winter Orchard', {
  authors: ['Tomas Reyes'],
  tier: 'same_edition',
  reason: 'larger',
  members: [
    member('g4a', { size_bytes: 4_200_000, path: '/books/Tomas Reyes/Winter Orchard' }),
    member('g4b', { size_bytes: 3_900_000, path: '/books/Tomas Reyes/Winter Orchard (1)' }),
  ],
})
export const ferry = group('g5', 'Night Ferry', {
  kind: 'audiobook',
  authors: ['Hal Okafor'],
  reason: 'longer',
  members: [
    audio('g5a', {
      size_bytes: 286_000_000,
      running_seconds: 35_880,
      narrators: ['Dev Patel-Rhodes'],
      path: '/audiobooks/Hal Okafor/Night Ferry',
    }),
    audio('g5b', {
      format: 'mp3',
      tracks: 75,
      size_bytes: 341_000_000,
      running_seconds: 22_200,
      narrators: ['Sam Whitlow'],
      path: '/audiobooks/Hal Okafor/Night Ferry (MP3)',
    }),
  ],
})
export const cartographer = group('g6', "The Cartographer's Daughter", {
  authors: ['Lena Moreau'],
  reason: 'languages',
  recommended: null,
  members: [
    member('g6a', {
      size_bytes: 2_600_000,
      path: "/books/Lena Moreau/The Cartographer's Daughter",
    }),
    member('g6b', {
      size_bytes: 2_900_000,
      language: 'French',
      path: "/books/Lena Moreau/The Cartographer's Daughter (FR)",
    }),
  ],
})
export const groups = [harbour, saltRoad, lanterns, orchard, ferry, cartographer]

export const duplicatesRead = (extra: Partial<DuplicatesView> = {}): DuplicatesView => ({
  schema_version: 'review-duplicates-v1',
  match: 'title_and_creator',
  groups,
  pairs: [
    { title: 'The Quiet Engine', authors: ['June Asare'], formats: ['epub', 'm4b'] },
    { title: 'Small Hours', authors: ['Ada Fenwick'], formats: ['epub', 'mp3'] },
  ],
  resolved: [{ title: 'Paper Moons', authors: ['Iris Vale'] }],
  left_out: 0,
  ...extra,
})
