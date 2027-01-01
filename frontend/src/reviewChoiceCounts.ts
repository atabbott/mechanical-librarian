import type { CaseDetailView } from './api/http'

type ReviewField = CaseDetailView['fields'][number]

// A changed pin asks even where no source offers a value: the pin itself is
// what the owner settles (ADR-0085, Amendment 2). So does an answer an upgrade
// could not carry: the field asks for a value or a pin (#3013).
export const asksWithoutChoices = (field: ReviewField) =>
  field.needsAttention &&
  (field.pin?.state === 'changed' || (field.destination !== 'cover' && Boolean(field.askedAgain)))

// The work rail shows primary fields and folds away one that is empty with
// nothing proposed, and asks nothing, until the owner asks for it. `railOffers` is the fields a
// case offers before that: Library and Detail name a book-level note's fields
// through it, so one case names the same fields on both pages (#1286).
export const primaryField = (field: ReviewField) => (field.inventoryRole ?? 'primary') === 'primary'
export const emptyUnproposed = (field: ReviewField) =>
  (field.currentRaw === null ||
    field.currentRaw === '' ||
    (Array.isArray(field.currentRaw) && field.currentRaw.length === 0)) &&
  field.proposedValues.length === 0 &&
  !asksWithoutChoices(field)
export const railOffers = (field: ReviewField) => primaryField(field) && !emptyUnproposed(field)
