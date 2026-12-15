// The work a Library address opens by `?work=`, which has no review case.
import { useState } from 'react'

import type { LibraryWorkView } from './api/http'

/**
 * A search or lens may temporarily hide the open work's card. Its row as last
 * listed is kept so the summary does not vanish mid-inspection and send the
 * owner back to the list; opening another work releases it. A work given its
 * first case stays as it was until that case is shown in its place (#2219), and
 * one whose case ended is kept as it was found, whatever the lens lists (#2220).
 */
export const useOpenedWork = (
  workId: string | undefined,
  works: readonly LibraryWorkView[],
): readonly [LibraryWorkView | undefined, (work: LibraryWorkView) => void] => {
  const [kept, setKept] = useState<LibraryWorkView | null>(null)
  const listed = workId ? works.find((work) => work.workId === workId) : undefined
  const held = kept !== null && kept.workId === workId ? kept : undefined
  if (listed && listed.reviewCaseId === undefined && kept !== listed) setKept(listed)
  return [listed?.reviewCaseId === undefined ? (listed ?? held) : (held ?? listed), setKept]
}
