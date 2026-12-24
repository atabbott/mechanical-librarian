# Install Mechanical Librarian {{version}}

This folder runs the published image `{{image}}` with Docker Compose.

## Requirements

- Docker Engine 25 or newer and Docker Compose v2.24.4 or newer.
- An Audiobookshelf server, 2.26.0 or later, and an API key for it.
- Your ebook and audiobook folders, readable on the Docker host.

## Check the download

Do this check in the download folder, not in this unpacked folder. The
download folder is the one that holds
`mechanical-librarian-{{version}}-bundle.tar.gz` and `SHA256SUMS`. It is
one level above this folder. Run this there:

```text
sha256sum --ignore-missing -c SHA256SUMS
```

`SHA256SUMS` lists every file in the release, not only the bundle. You
need only the bundle and `SHA256SUMS`. The `--ignore-missing` option skips
the release files you did not download.

It prints `mechanical-librarian-{{version}}-bundle.tar.gz: OK` when the
download matches the release. On any other result, delete both downloaded
files and the `mechanical-librarian-{{version}}` folder, and download both
files again.

`FAILED` means the bundle does not match the release. `no file was
verified` means `SHA256SUMS` has no line for the bundle under its current
name. On macOS, the built-in `sha256sum` prints nothing in that case and
reports success, so treat no output the same way. You likely downloaded
the wrong `SHA256SUMS` or renamed the bundle.

## Install

Run every command below in this folder.

1. Add each media folder in two places. First as a read-only mount in a new
   file, `compose.override.yaml`, beside `compose.yaml`:

   ```yaml
   services:
     mechanical-librarian:
       volumes:
         - /srv/media/books:/media/books:ro
   ```

   Then in the `mounts` list of `review-bootstrap.json`, which starts empty.
   `service_path` is the folder as Audiobookshelf reports it.
   `container_path` is where the mount above puts it:

   ```json
   "mounts": [
     {
       "name": "books",
       "container_path": "/media/books",
       "service_path": "/library/books",
       "read_only": true
     }
   ]
   ```

   Setup checks each library's folders against this list.
   [Media mounts](https://github.com/atabbott/mechanical-librarian/blob/v{{version}}/docs/operations/deployment.md#media-mounts)
   has the rules.

2. As supplied, the service answers only at `http://localhost:8080` on the
   Docker host. Two settings decide that address: the port binding
   `127.0.0.1:8080:8443` in `compose.yaml`, and `canonical_origin` in
   `review-bootstrap.json`. To reach the service from another machine or over
   HTTPS, change both now. Set `canonical_origin` in `review-bootstrap.json`,
   and replace the port binding in `compose.override.yaml`, under the same
   service as the mounts from step 1. For a host at `192.0.2.10` (replace with
   your address):

   ```yaml
   services:
     mechanical-librarian:
       ports: !override
         - "192.0.2.10:8080:8443"
   ```

   `!override` needs Docker Compose 2.24.4 or later. Without it, Compose adds
   the entry as a second binding and keeps the supplied one.
   [Network access](https://github.com/atabbott/mechanical-librarian/blob/v{{version}}/docs/operations/deployment.md#network-access)
   gives the values for each case.

3. Make `review-bootstrap.json` owner-only for the container user, UID 65532.
   Finish steps 1 and 2 first: after this, editing the file needs `sudo`.

   ```text
   sudo chown 65532:65532 review-bootstrap.json
   sudo chmod 600 review-bootstrap.json
   ```

4. Start it:

   ```text
   docker compose up -d
   ```

5. Print the setup claim token:

   ```text
   docker compose exec mechanical-librarian cat /data/private/setup-claim-token
   ```

6. Open `http://localhost:8080`, or the origin you set in step 2. Setup asks
   for the token first.
   [First-run setup](https://github.com/atabbott/mechanical-librarian/blob/v{{version}}/docs/operations/deployment.md#first-run-setup)
   lists its steps.

Mechanical Librarian writes nothing to Audiobookshelf until you allow writes
for a library in Activity.

Stop it with `docker compose down`. Adding `-v` deletes everything it has
stored. Before you install a later release, read
[Upgrades](https://github.com/atabbott/mechanical-librarian/blob/v{{version}}/docs/operations/upgrades.md)
and
[Backups and recovery](https://github.com/atabbott/mechanical-librarian/blob/v{{version}}/docs/operations/backups-and-recovery.md).
