import type { ReviewHttp } from '../api/http'
import { useKeptUntil, useRestorePoint } from '../restorePointDay'
import { Button } from './Button'

/** What the owner replaced while a restore point is kept (#2770). */
export type ReplacedSecret = 'key' | 'password'

// Every word the offer shows, in one place.
const cost = 'Without it you cannot put back the database from before that upgrade.'
const restorePointOfferCopy = {
  label: 'Restore point notice',
  key: (day: string | null) =>
    `The restore point holds your keys as they were before the upgrade${day === null ? '' : `, until ${day}`}. ${cost}`,
  password: (day: string | null) =>
    `${day === null ? 'A' : `Until ${day}, a`} database put back from the restore point uses the password from before the upgrade. ${cost}`,
  delete: 'Delete restore point',
  dismiss: 'Keep restore point',
} as const

/**
 * The offer Settings shows after a key or the password is replaced while a
 * restore point is kept, since that copy holds the earlier value until it
 * lapses. Delete opens the restore point row's own question in Access; Keep
 * closes the offer. Nothing is deleted from here.
 */
export const RestorePointOffer = ({
  http,
  replaced,
  onDelete,
  onDismiss,
}: {
  http: ReviewHttp
  replaced: ReplacedSecret
  onDelete: (revision: string) => void
  onDismiss: () => void
}) => {
  const query = useRestorePoint(http)
  const revision = query.data?.revision ?? null
  const day = useKeptUntil(query.data?.deletes_at ?? null)
  if (revision === null) return null
  return (
    <section className="settings-restore-offer" aria-label={restorePointOfferCopy.label}>
      <p role="status">{restorePointOfferCopy[replaced](day)}</p>
      <div>
        <Button type="button" onClick={() => onDelete(revision)}>
          {restorePointOfferCopy.delete}
        </Button>
        <Button type="button" onClick={onDismiss}>
          {restorePointOfferCopy.dismiss}
        </Button>
      </div>
    </section>
  )
}
