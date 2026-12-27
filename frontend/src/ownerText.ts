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
