# MusicBrainz caching proxy for nginx

An nginx configuration that sits between your own tools and the MusicBrainz web service. It:

- caches answers (30 days; entries unused for 90 days are dropped);
- sends a proper User-Agent and spaces requests to musicbrainz.org 1 second apart, queued rather than rejected;
- optionally asks a local MusicBrainz mirror first and falls back to musicbrainz.org.

## Files

| File | Goes to |
|---|---|
| `musicbrainz-proxy.conf` | `/etc/nginx/conf.d/` (upstream queue, mirror routing, `:8083` listener) |
| `musicbrainz-site.conf.example` | copy and edit, then `/etc/nginx/conf.d/musicbrainz-site.conf` |
| `musicbrainz-cache-common.conf` | `/etc/nginx/snippets/` |
| `musicbrainz-location.conf` | `/etc/nginx/snippets/`, included in your site's server block; provides `/mb/` |
| `mirror/` | optional, on the mirror machine: release search without Solr |

## Install

```bash
D=/path/to/this/folder
SITE=/path/to/your/musicbrainz-site.conf      # your edited copy of the example
sudo mkdir -p /var/cache/nginx-mb && sudo chown www-data: /var/cache/nginx-mb   # the path in your site file
sudo ln -sf "$SITE" /etc/nginx/conf.d/musicbrainz-site.conf
sudo ln -sf $D/musicbrainz-proxy.conf        /etc/nginx/conf.d/
sudo ln -sf $D/musicbrainz-cache-common.conf /etc/nginx/snippets/
sudo ln -sf $D/musicbrainz-location.conf     /etc/nginx/snippets/
# in your server block:  include /etc/nginx/snippets/musicbrainz-location.conf;
sudo nginx -t && sudo systemctl reload nginx
```

## Endpoints

| Address | For |
|---|---|
| `/mb/...` on your site | browser apps, e.g. `/mb/release/?fmt=json&query=barcode:5099902894225` |
| `*:8083/ws/2/...` | Docker containers; only `127.0.0.1` and `172.16.0.0/12` are allowed |
| `127.0.0.1:8084` | internal: mirror first |
| `127.0.0.1:8082` | internal: 1 request/second queue to musicbrainz.org |

The `X-Cache` response header shows `HIT`, `MISS` or `EXPIRED`. JSON and XML answers are cached separately.
musicbrainz.org is reached over IPv4 only, and its name is resolved through systemd-resolved (`127.0.0.53`).

## Optional local mirror

Set `$mb_mirror_host` in the site file.

| Request | Goes to |
|---|---|
| lookup (no `query=`) | mirror port 5000, the MusicBrainz web service |
| search by `barcode:` or `catno:` | mirror port 5001, the search service in [`mirror/`](mirror/README.md) |
| other search with `fmt=json` | mirror port 5001; it should answer 501 for queries it can't serve |
| other search (XML) | musicbrainz.org |

A 404, 5xx, refused connection or 2 s connect timeout from the mirror falls back to musicbrainz.org.

## Licence

MIT, see [LICENSE](LICENSE).
