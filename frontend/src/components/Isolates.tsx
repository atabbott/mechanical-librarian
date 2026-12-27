/**
 * A sentence written as one string, with each value `isolated()` marked in it
 * set in a `<bdi>`, so a copied line and an accessible name hold only the words
 * and never the invisible marks (#2558).
 */
export const Isolates = ({ text }: { text: string }) =>
  text
    .split(/\u2068([^\u2069]*)\u2069/u)
    .map((part, index) => (index % 2 ? <bdi key={index}>{part}</bdi> : part))
