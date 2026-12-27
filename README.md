# Mechanical Librarian

Mechanical Librarian keeps the metadata and covers in a self-hosted ebook and
audiobook library correct. It runs as one container beside
[Audiobookshelf](https://www.audiobookshelf.org/). It reads the library and the
book files and gathers evidence from public catalogues. It decides each field
from that evidence and asks you only where your judgement is likely to help.

It is evidence-first rather than AI-first. Every proposed value carries the
evidence behind it. Routine decisions follow rules that give the same answer
for the same evidence. Mechanical Librarian writes nothing to a library until
you give write permission for that library. Each write goes through
Audiobookshelf's own API, and Mechanical Librarian then reads the new value
back to confirm it.

## Status

Mechanical Librarian is pre-release. It has no published image yet. You can
build and run it from source. After the
[steps before every upgrade](docs/operations/upgrades.md#before-every-upgrade),
building a new release and starting it is the whole upgrade. When a new build
changes what preparation makes or how your answers are stored, the container
updates the database when it starts. It keeps your settings, consents, write
history and answers, keeps a restore point, and lists in Activity anything it
set aside. A build that cannot convert the stored format needs a clean
rebuild, which empties Mechanical Librarian's database and leaves
Audiobookshelf as it is. The [changelog](CHANGELOG.md) marks each change that
needs either.

What works today:

- Guided first-run setup in the browser. You claim the install, connect
  Audiobookshelf, choose libraries and metadata sources, and press Start to
  open Library. Setup finds each library's folders on the read-only mounts.
- Background preparation of every ebook and audiobook. Local evidence comes
  from EPUB packages, AZW3 and MOBI file headers and audio files. Ebook
  catalogue evidence comes from Hardcover, Open Library, Inventaire, Google
  Books and iTunes Search. Audiobook catalogue evidence comes from Audible,
  Audnexus, AudioSilo, Hardcover and Open Library. iTunes Search also supplies
  an audiobook's cover while its Cover evidence switch in Settings is on.
  Books in any language can be prepared, and matching is tuned for English.
- The workspace you sign in to: Library (with Attention and work detail),
  Policy, Activity and Settings. Attention holds only the fields that need a
  decision.
- Linking a work to the record that is its book, from Find this book on the
  work in Library, or for many works at once from a file of ISBNs or ASINs in
  Settings.
- Automatic decisions for the options that a qualification record names.
  Mechanical Librarian records every outcome in History.
- Writes to Audiobookshelf. Before each write, Mechanical Librarian checks
  that the planned change still matches the library. It checks its whole
  database for damage before the first write after a start, when it sees that
  another program has changed the file, and when the last check is 15 minutes
  old.
- An optional AI cover reviewer and optional description advice, from an
  Anthropic, OpenAI or OpenRouter model. Reviewers are advisory only and never
  receive library credentials.
- Plain words in the workspace, which is built to WCAG 2.2 AA. It works by
  keyboard and stays usable on phones and at 200% text.

[GitHub milestones](https://github.com/atabbott/mechanical-librarian/milestones)
hold what comes next, and the [roadmap](docs/product/roadmap.md) summarises
them. The next milestones improve audiobook matching, cover choice and series
handling, and lead to the 1.0.0 first public release.

## Running it

The [deployment guide](docs/operations/deployment.md) has the details. In
short, from a clone of this repository:

```text
# in compose.yaml, add each media folder as a read-only volume with its
# ML_MOUNT_ variable (see the deployment guide)
docker compose up --build -d
docker compose logs mechanical-librarian   # shows the setup claim token
```

Then open `http://localhost:8080` and enter the claim token to start first-run
setup.

Mechanical Librarian reads your media folders through read-only mounts. It
never edits Audiobookshelf's database directly.

## Documentation

- [PRODUCT.md](PRODUCT.md): what the product is for and the boundaries it keeps.
- [Documentation index](docs/README.md): operations, reference, architecture
  and decisions.
- [CONTRIBUTING.md](CONTRIBUTING.md): how to build, test and propose changes.
- [SECURITY.md](SECURITY.md): how to report a vulnerability.

## Licence

[AGPL-3.0-or-later](LICENSE). The workspace bundles the Inter typeface,
which is licensed under the
[SIL Open Font License 1.1](LICENSES/Inter-OFL-1.1.txt).
