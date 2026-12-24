# Install Mechanical Librarian {{version}}

This folder runs the published image `{{image}}` with Docker Compose. The full
guide is [Deployment](https://github.com/atabbott/mechanical-librarian/blob/v{{version}}/docs/operations/deployment.md).

## Requirements

- Docker Engine 25 or newer and Docker Compose v2.20 or newer.
- An Audiobookshelf server, 2.26.0 or later, and an API key for it.
- Your ebook and audiobook folders, readable on the Docker host.

## Install

1. Before unpacking, check the download in the folder that holds it and
   `SHA256SUMS`:

   ```text
   sha256sum -c SHA256SUMS
   tar -xzf mechanical-librarian-{{version}}-bundle.tar.gz
   cd mechanical-librarian-{{version}}
   ```

2. Add each media folder in two places. First as a read-only mount in
   `compose.override.yaml` beside `compose.yaml`:

   ```yaml
   services:
     mechanical-librarian:
       volumes:
         - /srv/media/books:/media/books:ro
   ```

   Then in the `mounts` list of `review-bootstrap.json`, mapping the folder
   Audiobookshelf reports to the path inside the container:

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

3. To reach the service from another machine or over HTTPS, set
   `canonical_origin` in `review-bootstrap.json` and the port first, as
   [Network access](https://github.com/atabbott/mechanical-librarian/blob/v{{version}}/docs/operations/deployment.md#network-access)
   describes. Otherwise it answers only at `http://localhost:8080`.

4. Make `review-bootstrap.json` owner-only for the container user:

   ```text
   sudo chown 65532:65532 review-bootstrap.json
   sudo chmod 600 review-bootstrap.json
   ```

5. Start it:

   ```text
   docker compose up -d
   ```

6. Read the setup claim token, open `http://localhost:8080` and follow setup:

   ```text
   docker compose exec mechanical-librarian cat /data/private/setup-claim-token
   ```

Nothing is written to Audiobookshelf until you turn writes on for a library in
Activity.

Stop it with `docker compose down`. Adding `-v` deletes everything it has
stored. [Upgrades](https://github.com/atabbott/mechanical-librarian/blob/v{{version}}/docs/operations/upgrades.md)
and [backups](https://github.com/atabbott/mechanical-librarian/blob/v{{version}}/docs/operations/backups-and-recovery.md)
have their own pages.
