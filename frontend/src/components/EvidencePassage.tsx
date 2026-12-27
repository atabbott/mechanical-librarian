import type { EvidencePassageView } from '../api/http'
import { claimBasisLabels } from '../labels'

/** Where in the owner's own file a value was read, then the words there. */
export function EvidencePassage({ passage }: { passage: EvidencePassageView | null | undefined }) {
  return passage ? (
    <p className="evidence-passage">
      {claimBasisLabels[passage.basis]}: “<bdi>{passage.text}</bdi>”
    </p>
  ) : null
}
