import { useState } from 'react'

import type { ReviewHttp } from './api/http'
import { queryWorkClass, useRetainedQuery } from './queryWork'

// The server's page size.
const pageSize = 100

/** The files and their page, for the section and the link to it. */
export function useFileCensus(http: Pick<ReviewHttp, 'getFileCensus'>) {
  const [page, setPage] = useState(1)
  const read = useRetainedQuery({
    queryKey: ['file-census', page] as const,
    queryFn: (context) => http.getFileCensus(page, context.signal, queryWorkClass(context)),
    retry: false,
  })
  const settled = !read.isPending && !read.isPlaceholderData
  const pages = read.data ? Math.max(1, Math.ceil(read.data.listed / pageSize)) : page
  // Files leave the list as they are put right, so this can be past its last page.
  if (settled && page > pages) setPage(pages)
  return { read, settled, page, pages, setPage }
}
export type FileCensus = ReturnType<typeof useFileCensus>
