// How the text an owner types is spelled and compared, as the store does it.
// A listed name keeps its invisible spelling marks. One of them, U+FEFF, is
// blank space to a browser but not to the store, so it is left where it stands.
export const nameText = (value: string) =>
  value
    .normalize('NFC')
    .replace(/[^\S\uFEFF]+/gu, ' ')
    .replace(/^ | $/gu, '')
// The marks of `SPELLING_MARKS` on the server, which show nothing.
const spellingMarks = /[\u00AD\u061C\u200C-\u200F\u2060\uFEFF]/gu
// Names that differ only by case, composition or an invisible mark are one
// name, as the store compares them (#1523). The store case-folds; this folds
// each character the same way: the round trip through capitals takes ß and ẞ
// to "ss", and a dotless ı stays itself, because case folding keeps it apart
// from i and I.
const foldCharacter = (character: string) =>
  character === 'ı' ? character : character.toUpperCase().toLowerCase().toUpperCase().toLowerCase()
export const nameKey = (name: string) =>
  Array.from(nameText(name.replace(spellingMarks, '')).normalize('NFC'), foldCharacter)
    .join('')
    .normalize('NFC')
// Audiobookshelf keeps the authors a work has in their order and spelling and
// adds new names after them, matching names by lower case, so authors are
// recorded that way: any other never reads back as sent (#2880, #2884).
export const storedAuthors = (current: unknown, names: readonly string[]) => {
  const held = new Map<string, string>()
  for (const name of Array.isArray(current) ? current : []) {
    if (typeof name !== 'string') continue
    const key = name.toLowerCase()
    if (!held.has(key)) held.set(key, name)
  }
  const wanted = new Set(names.map((name) => name.toLowerCase()))
  const position = new Map(
    [...held.keys()].filter((key) => wanted.has(key)).map((key, index) => [key, index]),
  )
  const at = (name: string) => position.get(name.toLowerCase()) ?? 0
  return [
    ...names
      .filter((name) => position.has(name.toLowerCase()))
      .map((name) => held.get(name.toLowerCase()) ?? name)
      .sort((a, b) => at(a) - at(b)),
    ...names.filter((name) => !position.has(name.toLowerCase())),
  ]
}
