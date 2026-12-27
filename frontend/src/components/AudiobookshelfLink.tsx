/** A work's own page in Audiobookshelf, in a new tab. */
export function AudiobookshelfLink({ page, className }: { page: string; className?: string }) {
  return (
    <a className={className} href={page} target="_blank" rel="noreferrer">
      Open in Audiobookshelf
    </a>
  )
}
