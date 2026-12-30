import type { PolicyDraft } from './api/http'
import { fieldDefaults } from './policyFields'

// Keep a tab's edits over a newer policy. A field changed in both places takes
// the current policy, as Settings does; a preview is never retained with it.
export const rebasePolicyDraft = (
  base: PolicyDraft,
  draft: PolicyDraft,
  active: PolicyDraft,
): PolicyDraft => {
  const options = { ...active.options }
  const destinations = { ...active.destinations }
  let kept = false
  for (const [field, fallback] of Object.entries(fieldDefaults)) {
    const previousOption = base.options[field] ?? fallback.option
    const editedOption = draft.options[field] ?? fallback.option
    const previousDestination = base.destinations[field] ?? fallback.destination
    const editedDestination = draft.destinations[field] ?? fallback.destination
    // A destination may be disallowed for the new option. Never pair edits
    // from two different policies on one field.
    if (
      (active.options[field] ?? fallback.option) !== previousOption ||
      (active.destinations[field] ?? fallback.destination) !== previousDestination
    )
      continue
    if (editedOption !== previousOption) {
      options[field] = editedOption
      kept = true
    }
    if (editedDestination !== previousDestination) {
      destinations[field] = editedDestination
      kept = true
    }
  }
  return kept ? { name: 'Custom policy', options, destinations } : active
}
