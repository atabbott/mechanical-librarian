import type { DescriptionAdviceView } from './api/http'
import { unconfirmedBookCopy } from './reviewerPauses'
import { descriptionHeldCopy, descriptionSpendingCopy, noPriceModel } from './reviewerSpending'

/** `unpricedModel`: the description model lists no price while a monthly limit is set (ADR-0120). */
export const descriptionAdviceStatus = (
  advice: DescriptionAdviceView,
  selected = false,
  unpricedModel = false,
) => {
  if (selected) {
    if (advice.application_outcome === 'verified') return 'Written to your library and checked.'
    if (advice.application_outcome === 'no_change_required')
      return 'No change needed. Your library already has this description.'
    return advice.selected_advice?.current
      ? 'Activity shows whether your library was changed.'
      : 'Out of date. History still lists it.'
  }
  if (advice.state === 'requested' || advice.state === 'running')
    return 'Preparing description advice…'
  if (advice.failure === 'unavailable')
    return 'The description adviser is unavailable. Check it in Settings → Reviewer, then retry.'
  if (advice.failure === 'daily_limit')
    return 'Mechanical Librarian reached its daily limit of description suggestions. This suggestion is asked for again when the limit resets.'
  if (advice.failure === 'spending_limit')
    return unpricedModel ? noPriceModel : descriptionSpendingCopy
  if (advice.failure === 'spending_held') return descriptionHeldCopy
  if (advice.failure === 'unconfirmed_charges' && advice.engine !== null)
    return unconfirmedBookCopy(advice.engine, 'suggestion')
  if (advice.failure === 'invalid_output')
    return 'The adviser’s answer could not be read. Retry later.'
  if (advice.state === 'interrupted') return 'Preparing advice was interrupted. Retry to ask again.'
  if (!advice.current)
    return 'This advice is out of date. Choose another value, or retry to ask for new advice.'
  // Text the description reader refuses is never written (#1995).
  if (!advice.readable) return 'This advice’s formatting cannot be read. Retry description advice.'
  return advice.candidate?.output.disposition === 'needs_review'
    ? 'The adviser was unsure of this text, so Automatic never applies it.'
    : 'Ready to choose.'
}
