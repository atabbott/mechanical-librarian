# Support

Mechanical Librarian runs as one self-hosted container, from the published
image or one you build from source
([Deployment](docs/operations/deployment.md)).

The newest release of the newest 1.x line gets fixes. For 30 days after a new
minor release, the previous line still gets security fixes and fixes for
defects the maintainer judges serious. [CHANGELOG.md](CHANGELOG.md) lists
what each release changes.

Support covers only the platforms and versions in
[Compatibility](docs/reference/compatibility.md).

## Where to ask

- **Questions, setup help and early ideas:** the
  [discussion forum](https://github.com/atabbott/mechanical-librarian/discussions).
- **Reproducible defects and accepted feature proposals:** the
  [issue tracker](https://github.com/atabbott/mechanical-librarian/issues).
- **Suspected vulnerabilities:** the private route in [SECURITY.md](SECURITY.md),
  never a public post.

Never post API tokens, credentials, private URLs, complete library exports,
book contents or unredacted logs.

## What a useful report contains

- the release version or image digest, or the commit for a build from source;
- host operating system, architecture and container runtime;
- Audiobookshelf version and any other relevant service versions;
- the smallest configuration that reproduces the problem, with secrets removed;
- exact steps, expected behaviour and actual behaviour;
- relevant job IDs, preparation or **Preparation stopped** references, and
  timestamps; and
- a support bundle, if it helps. The API builds a redacted bundle of at most
  64 KiB; review its preview before sharing. See
  [Observability](docs/operations/observability.md#support-bundle).

Maintainers should not need access to your live library or host to diagnose an
ordinary failure.
