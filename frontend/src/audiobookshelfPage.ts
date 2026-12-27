import type { WorkAddress } from './api/http'
import { useSettingsRead } from './libraryNames'
import { useReviewContext } from './router'

/**
 * The address of a work's own page in Audiobookshelf, or null until Settings
 * says where the owner's browser opens it. Every version serves an item at
 * `/item/<id>`, below any path the address has.
 */
export const useAudiobookshelfPage = (address: WorkAddress | undefined) => {
  const { http } = useReviewContext()
  const base = useSettingsRead(http, address !== undefined).data?.document.connections.find(
    (connection) => connection.name === address?.connection,
  )?.browser_address
  return address && base
    ? `${base.replace(/\/+$/u, '')}/item/${encodeURIComponent(address.item)}`
    : null
}
