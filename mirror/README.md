# Release search for a MusicBrainz mirror without Solr

A [musicbrainz-docker](https://github.com/metabrainz/musicbrainz-docker) mirror needs Solr for `/ws/2/...?query=`
searches, which is too heavy for a small machine. This service answers the common *release* searches straight from the
mirror's Postgres database instead, as MusicBrainz JSON. Without Solr the mirror ran on 4 cores and 6 GB of RAM.

| Path | What |
|---|---|
| `search/` | the service, `mb_barcode.py`, on port 5001 |
| `compose/barcode-search.yml` | adds the service to musicbrainz-docker |
| `compose/no-search.yml` | keeps Solr and the indexer from starting; Postgres memory settings |
| `sql/schema.sql` | schema `local_search`: the functions behind the text index |
| `sql/indexes.sql` | barcode and catalogue-number indexes |
| `sql/undo.sql` | removes all of it |

## Install

Start with a musicbrainz-docker checkout whose database is already imported.

```bash
R=/path/to/this/repo
cd /path/to/musicbrainz-docker
ln -s $R/mirror/search  local/barcode-search
ln -s $R/mirror/compose local/compose
# in .env (append to COMPOSE_FILE if you already set one):
#   COMPOSE_FILE=docker-compose.yml:local/compose/no-search.yml:local/compose/barcode-search.yml
docker compose exec -T db psql -U musicbrainz -d musicbrainz_db < $R/mirror/sql/schema.sql
docker compose exec -T db psql -U musicbrainz -d musicbrainz_db < $R/mirror/sql/indexes.sql
docker compose up -d --build
```

The service then builds the text index itself (about 3 minutes, 1 GB of disk, for 6 million releases). Text searches
answer 503 until it is ready. After a full re-import, run both SQL files again.

Check: `curl -s http://localhost:5001/health`.

## What it answers

`GET /ws/2/release?fmt=json&query=...`, with

- `barcode:X`, `barcode:(X OR Y)`, `catno:"X"`: spaces, hyphens, dots, slashes and case are ignored; a barcode also
  matches its UPC-A/EAN-13 twin;
- `release:"title"`, `artist:"name"`, joined by `AND` with each other or with a barcode or catalogue number;
- free text: every word must be in the title or the artist credit.

Case, accents and punctuation are ignored. Everything else (`OR` elsewhere, `NOT`, wildcards, other fields, other
entities, XML) answers 501, which the nginx proxy sends on to musicbrainz.org. Scores differ in detail from
musicbrainz.org's.

**No match:** with `LOCAL_SEARCH_EMPTY_200=1` (set in `barcode-search.yml`) the answer is 200 with `count: 0` and
`mirror-data-until`, the date the mirror's data runs to; the proxy caches it for an hour. With `0` it is 404, and the
proxy asks musicbrainz.org.

## Keeping the index current

The service checks every 5 minutes whether replication has brought new data and re-indexes the changed releases. It
rebuilds the whole index every 7 days. By hand:

```bash
docker compose exec barcode-search python3 /app/mb_barcode.py --refresh    # or --rebuild
```

It also reads the index into the page cache at start and every 3 hours, which matters on a spinning disk. The settings
are environment variables (`LOCAL_SEARCH_*`) at the top of `mb_barcode.py`.

## Security

The service and the mirror have no login and listen on all interfaces. Keep ports 5000 and 5001 on a trusted network.
The database password in `mb_barcode.py` is musicbrainz-docker's default; set `MB_DSN` if you changed it.
