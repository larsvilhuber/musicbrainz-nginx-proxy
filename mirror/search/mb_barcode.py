#!/usr/bin/env python3
"""Release search for a MusicBrainz mirror without Solr: barcode, catalogue number, title, artist.

The mirror runs without the search indexes, so its own /ws/2/release?query=... cannot work. This service answers
the common Lucene query shapes for finding a release, as MusicBrainz JSON:

    barcode / catalogue number alone (original behaviour; JSON = the mirror's own lookups + "score": 100):
        GET /ws/2/release?query=barcode:(A OR B ...)&fmt=json&limit=N      (also barcode:A, barcode:"A")
        GET /ws/2/release?query=catno:"X"&fmt=json&limit=N
      Matching ignores spaces, hyphens, dots, slashes and case ("836 484-1" = "8364841"); a barcode also
      matches its UPC-A / EAN-13 twin (leading 0). Exact spellings come first.

    text search, clauses joined by AND, quoted phrases or single words:
        release:"Crest Of A Knave" AND artist:"Jethro Tull"      release:"Aquaplano"      artist:"Paolo Conte"
        barcode:"0044114159018" AND release:"..."                 catno:"..." AND artist:"..."
        Paolo Conte Aquaplano       (free text: every word in the title or the artist credit)
      Case and accents are ignored; a quoted phrase must appear as consecutive words, as on musicbrainz.org.
      Words come from local_search.release_text (one row per release: positional tsvector of the title, weight A,
      and the artist credit, weight B; GIN index), kept current by the refresh thread below. The JSON is built
      straight from the database (same fields as musicbrainz.org's search answer) with a score: 100 when the
      title / artist credit are exactly the words asked for, less when they hold more words.

Anything else (OR, NOT, wildcards, fuzzy, other fields, fmt other than json) answers 501, no match 404, and
trouble 503: the nginx proxy then asks musicbrainz.org. See mirror/README.md.
"""
import json, math, os, re, sys, threading, time, traceback, urllib.parse, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import psycopg
from concurrent.futures import ThreadPoolExecutor

DSN = os.environ.get("MB_DSN", "host=db dbname=musicbrainz_db user=musicbrainz password=musicbrainz")
WS = os.environ.get("MB_WS", "http://musicbrainz:5000/ws/2")
INC = "artist-credits+labels+release-groups+media"
MAXLIM = 25                      # barcode / catno (each result is one lookup on the mirror's web service)
TEXT_MAXLIM = 100                # text search (JSON built in one query)
CAP = int(os.environ.get("LOCAL_SEARCH_CAP", "3000"))                 # candidates scored per text search
REFRESH_EVERY = int(os.environ.get("LOCAL_SEARCH_CHECK_SECONDS", "300"))
REBUILD_DAYS = float(os.environ.get("LOCAL_SEARCH_REBUILD_DAYS", "7"))  # full rebuild (catches artist renames)
PREWARM_EVERY = int(os.environ.get("LOCAL_SEARCH_PREWARM_SECONDS", "10800"))
JSON_PARALLEL = int(os.environ.get("LOCAL_SEARCH_JSON_PARALLEL", "4"))
# read into the OS page cache with release_text: the indexes the JSON query walks for each release
PREWARM = os.environ.get("LOCAL_SEARCH_PREWARM", ",".join("musicbrainz." + x for x in (
    "release_pkey", "release_country_pkey", "release_unknown_country_pkey", "release_label_idx_release",
    "medium_idx_release_position", "release_group_pkey", "release_group_secondary_type_join_pkey",
    "artist_credit_pkey", "artist_credit_name_pkey", "artist_pkey", "label_pkey"))).split(",")
# No match: 200 + count 0 ("no releases, as of the mirror's data date") instead of 404 (which nginx
# forwards to musicbrainz.org). Applies to text and barcode / catno searches. The empty answer names the
# date the mirror's data runs to ("mirror-data-until", header X-Mirror-Data-Until) and is cached by nginx
# for EMPTY_CACHE_S only (X-Accel-Expires), so a release the next replication brings is found soon after.
TEXT_EMPTY_200 = os.environ.get("LOCAL_SEARCH_EMPTY_200", "0") == "1"
EMPTY_CACHE_S = int(os.environ.get("LOCAL_SEARCH_EMPTY_CACHE_S", "3600"))
TIMEOUT_MS = 15000

CATNO_KEY = "regexp_replace(lower({}::text), '[[:space:]./-]', '', 'g')"   # = index local_release_label_idx_catno_key
SEP = re.compile(r"[\s./-]")


def connect():
    c = psycopg.connect(DSN, autocommit=True)
    c.execute("SET statement_timeout = %d" % TIMEOUT_MS)
    return c


# ---------------------------------------------------------------- query parsing (a small Lucene subset)
FIELDS = {"release", "artist", "barcode", "catno"}
TOK = re.compile(r'\s*(?:([A-Za-z_]+):\s*)?("(?:[^"\\]|\\.)*"|\((?:[^()"\\]|\\.)*\)|(?:[^\s"()\\]|\\.)+)')
SPECIAL = re.compile(r'(?<!\\)[*?~^\[\]{}]')


class Unsupported(Exception):
    pass


def unescape(s):
    return re.sub(r"\\(.)", r"\1", s)


def parse(q):
    """-> dict field -> list of values ('free' for unfielded text). Raises Unsupported."""
    out = {"release": [], "artist": [], "barcode": [], "catno": [], "free": []}
    pos, n = 0, 0
    while pos < len(q):
        if not q[pos:].strip():
            break
        m = TOK.match(q, pos)
        if not m or m.end() == pos:
            raise Unsupported("syntax")
        pos = m.end()
        field, val = (m.group(1) or "").lower(), m.group(2)
        if not field and val in ("AND", "&&"):
            continue
        if not field and (val in ("OR", "NOT", "||", "TO") or val[0] in "+-!"):
            raise Unsupported("operator " + val)
        if field and field not in FIELDS:
            raise Unsupported("field " + field)
        if val.startswith('"'):
            vals = [unescape(val[1:-1])]
        elif val.startswith("("):
            if field != "barcode":
                raise Unsupported("group")
            vals = [x for x in re.split(r"\s+OR\s+", val[1:-1].strip()) if x.strip()]
            if any(SPECIAL.search(x) or re.search(r"\s(AND|NOT)\s", x) for x in vals):
                raise Unsupported("group")
            vals = [unescape(x.strip().strip('"')) for x in vals]
        else:
            if SPECIAL.search(val):
                raise Unsupported("wildcard / fuzzy")
            vals = [unescape(val)]
        if field == "barcode" and len(vals) > 1 and n:
            raise Unsupported("barcode OR-list with other clauses")
        out[field or "free"].extend(v for v in vals if v.strip())
        n += 1
    if not any(out.values()):
        raise Unsupported("empty")
    if len(out["catno"]) > 1 or (len(out["barcode"]) > 1 and n > 1):
        raise Unsupported("several catno / barcode clauses")
    return out


def barcode_variants(codes):
    """exact codes (separators removed), and the UPC-A / EAN-13 twin of each."""
    exact = [SEP.sub("", c) for c in codes]
    twins = []
    for c in exact:
        if c.isdigit() and len(c) == 12:
            twins.append("0" + c)
        elif c.isdigit() and len(c) == 13 and c.startswith("0"):
            twins.append(c[1:])
    return exact, [t for t in twins if t not in exact]


# ---------------------------------------------------------------- barcode / catno alone (original path)
def code_ids(c, p, limit=None):
    """[(release id, gid, exact)] for the barcode or catno clause of p, exact spellings first."""
    lim = " LIMIT %d" % limit if limit else ""
    if p["barcode"]:
        exact, twins = barcode_variants(p["barcode"])
        return c.execute(
            "SELECT id, gid::text, barcode = ANY(%s) FROM musicbrainz.release WHERE barcode = ANY(%s) "
            "ORDER BY barcode = ANY(%s) DESC, id" + lim, (exact, exact + twins, exact)).fetchall()
    cat = p["catno"][0]
    return c.execute(
        "SELECT r.id, r.gid::text, bool_or(lower(rl.catalog_number) = lower(%s)) AS exact "
        "FROM musicbrainz.release_label rl JOIN musicbrainz.release r ON r.id = rl.release "
        "WHERE " + CATNO_KEY.format("rl.catalog_number") + " = " + CATNO_KEY.format("%s") + " "
        "GROUP BY r.id, r.gid ORDER BY exact DESC, r.id" + lim, (cat, cat)).fetchall()


def release(gid):
    with urllib.request.urlopen("%s/release/%s?fmt=json&inc=%s" % (WS, gid, INC), timeout=20) as r:
        j = json.loads(r.read())
    j["score"] = 100
    return j


# ---------------------------------------------------------------- text search
RELEASE_JSON = """
SELECT r.id, json_strip_nulls(json_build_object(
  'id', r.gid,
  'status-id', rs.gid, 'status', rs.name,
  'packaging-id', rp.gid, 'packaging', rp.name,
  'artist-credit-id', ac.gid,
  'title', r.name,
  'disambiguation', nullif(r.comment, ''),
  'text-representation', CASE WHEN lg.id IS NOT NULL OR sc.id IS NOT NULL
                              THEN json_build_object('language', lg.iso_code_3, 'script', sc.iso_code) END,
  'artist-credit', (SELECT json_agg(json_build_object('name', acn.name, 'joinphrase', nullif(acn.join_phrase, ''),
                       'artist', json_build_object('id', a.gid, 'name', a.name, 'sort-name', a.sort_name,
                                                   'disambiguation', nullif(a.comment, ''))) ORDER BY acn.position)
                    FROM musicbrainz.artist_credit_name acn JOIN musicbrainz.artist a ON a.id = acn.artist
                    WHERE acn.artist_credit = r.artist_credit),
  'release-group', (SELECT json_build_object('id', rg.gid, 'type-id', pt.gid, 'primary-type-id', pt.gid,
                       'title', rg.name, 'primary-type', pt.name,
                       'secondary-types', (SELECT json_agg(st.name ORDER BY st.child_order, st.name)
                                           FROM musicbrainz.release_group_secondary_type_join j
                                           JOIN musicbrainz.release_group_secondary_type st ON st.id = j.secondary_type
                                           WHERE j.release_group = rg.id),
                       'secondary-type-ids', (SELECT json_agg(st.gid ORDER BY st.child_order, st.name)
                                           FROM musicbrainz.release_group_secondary_type_join j
                                           JOIN musicbrainz.release_group_secondary_type st ON st.id = j.secondary_type
                                           WHERE j.release_group = rg.id))
                    FROM musicbrainz.release_group rg
                    LEFT JOIN musicbrainz.release_group_primary_type pt ON pt.id = rg.type
                    WHERE rg.id = r.release_group),
  'date', ev.date,
  'country', ev.country,
  'release-events', ev.events,
  'barcode', r.barcode,
  'label-info', (SELECT json_agg(json_build_object('catalog-number', rl.catalog_number,
                    'label', CASE WHEN lb.id IS NOT NULL THEN json_build_object('id', lb.gid, 'name', lb.name) END)
                    ORDER BY rl.id)
                 FROM musicbrainz.release_label rl LEFT JOIN musicbrainz.label lb ON lb.id = rl.label
                 WHERE rl.release = r.id),
  'media', (SELECT json_agg(json_build_object('id', md.gid, 'position', md.position, 'title', nullif(md.name, ''),
               'format', mf.name, 'format-id', mf.gid,
               'track-count', md.track_count) ORDER BY md.position)
            FROM musicbrainz.medium md LEFT JOIN musicbrainz.medium_format mf ON mf.id = md.format
            WHERE md.release = r.id)
))::text
FROM musicbrainz.release r
JOIN musicbrainz.artist_credit ac ON ac.id = r.artist_credit
LEFT JOIN musicbrainz.release_status rs ON rs.id = r.status
LEFT JOIN musicbrainz.release_packaging rp ON rp.id = r.packaging
LEFT JOIN musicbrainz.language lg ON lg.id = r.language
LEFT JOIN musicbrainz.script sc ON sc.id = r.script
LEFT JOIN LATERAL (
  SELECT json_agg(e.j ORDER BY e.y, e.m, e.d) AS events,
         (array_agg(e.dt ORDER BY e.y, e.m, e.d))[1] AS date,
         (array_agg(e.cc ORDER BY e.y, e.m, e.d))[1] AS country
  FROM (
    SELECT rc.date_year AS y, rc.date_month AS m, rc.date_day AS d,
           local_search.mbdate(rc.date_year, rc.date_month, rc.date_day) AS dt, iso.codes[1] AS cc,
           json_build_object('date', local_search.mbdate(rc.date_year, rc.date_month, rc.date_day),
                             'area', json_build_object('id', ar.gid, 'name', ar.name, 'sort-name', ar.name,
                                                       'iso-3166-1-codes', iso.codes)) AS j
    FROM musicbrainz.release_country rc JOIN musicbrainz.area ar ON ar.id = rc.country
    LEFT JOIN LATERAL (SELECT array_agg(code ORDER BY code) AS codes FROM musicbrainz.iso_3166_1 WHERE area = ar.id) iso ON true
    WHERE rc.release = r.id
    UNION ALL
    SELECT ru.date_year, ru.date_month, ru.date_day, local_search.mbdate(ru.date_year, ru.date_month, ru.date_day),
           NULL, json_build_object('date', local_search.mbdate(ru.date_year, ru.date_month, ru.date_day))
    FROM musicbrainz.release_unknown_country ru WHERE ru.release = r.id
  ) e
) ev ON true
WHERE r.id = ANY(%s)
"""


def release_json(ids, c):
    """{release id: JSON text}. Cold rows come off a spinning disk: several connections read at once."""
    if len(ids) <= 3:
        return dict(c.execute(RELEASE_JSON, (ids,)).fetchall())
    n = min(JSON_PARALLEL, len(ids))
    chunks = [ids[i::n] for i in range(n)]

    def one(chunk):
        with connect() as c2:
            return c2.execute(RELEASE_JSON, (chunk,)).fetchall()
    with ThreadPoolExecutor(n) as ex:
        return {k: v for rows in ex.map(one, chunks) for k, v in rows}


def text_search(c, p, limit, offset):
    """-> (count, [release json]) or None when nothing matches."""
    t0 = time.time()
    # tsquery and word counts, normalised by the same SQL functions as the index
    parts, args = [], []
    for v in p["release"]:
        parts.append("local_search.phrase_q(%s, 'A')"); args.append(v)
    for v in p["artist"]:
        parts.append("local_search.phrase_q(%s, 'B')"); args.append(v)
    for v in p["free"]:
        parts.append("local_search.words_q(%s)"); args.append(v)
    if not parts:
        raise Unsupported("no text")
    words = "ARRAY[%s]" % ", ".join(["local_search.nwords(%s)"] * len(args))
    tsq, nw = c.execute("SELECT (%s)::text, %s" % (" && ".join(parts), words), args + args).fetchone()
    if tsq is None or 0 in nw:
        raise Unsupported("a clause without words")
    k = 0
    nq = {}
    for f in ("release", "artist", "free"):
        nq[f] = sum(nw[k:k + len(p[f])]); k += len(p[f])

    exact = None
    if p["barcode"] or p["catno"]:
        rows = code_ids(c, p)
        if not rows:
            return None
        exact = {r[0]: r[2] for r in rows}
    sql = ("SELECT t.id, length(ts_filter(t.tsv, '{a}')), length(ts_filter(t.tsv, '{b}')) "
           "FROM local_search.release_text t WHERE t.tsv @@ %s::tsquery")
    a = [tsq]
    if exact is not None:
        sql += " AND t.id = ANY(%s)"; a.append(list(exact))
    sql += " LIMIT %d" % CAP
    cands = []
    for rid, la, lb in c.execute(sql, a):
        s = 1.0
        if p["release"]:
            s *= math.sqrt(min(1.0, nq["release"] / max(1, la)))
        if p["artist"]:
            s *= math.sqrt(min(1.0, nq["artist"] / max(1, lb)))
        if p["free"]:
            s *= math.sqrt(min(1.0, nq["free"] / max(1, la + lb)))
        if exact is not None and not exact.get(rid):
            s *= 0.95
        cands.append((-s, rid))
    if not cands:
        return None
    t1 = time.time()
    top = min(s for s, _ in cands) or -1.0               # -score: as on musicbrainz.org, the best hit is 100
    cands = sorted((-round(s * 100 / top), rid) for s, rid in cands)
    page = cands[offset:offset + limit]
    js = release_json([rid for _, rid in page], c)
    out = []
    for neg, rid in page:
        if rid in js:                                    # gone from release since the last refresh: skip
            j = json.loads(js[rid])
            media = j.get("media") or []
            if media:                                    # as musicbrainz.org: total tracks before the media list
                j["track-count"] = sum(m.get("track-count") or 0 for m in media)
                j["media"] = j.pop("media")
            out.append({"id": j.pop("id"), "score": -neg, **j})
    log("search: %d candidates %.3f s, json %.3f s" % (len(cands), t1 - t0, time.time() - t1))
    return len(cands), out


# ---------------------------------------------------------------- keeping local_search.release_text current
BUILD = [
    "SET LOCAL maintenance_work_mem = '256MB'",
    "DROP TABLE IF EXISTS local_search.release_text_new",
    "CREATE TABLE local_search.release_text_new AS "
    "SELECT r.id, local_search.tsv(r.name, 'A') || local_search.tsv(ac.name, 'B') AS tsv "
    "FROM musicbrainz.release r JOIN musicbrainz.artist_credit ac ON ac.id = r.artist_credit",
    "ALTER TABLE local_search.release_text_new ADD CONSTRAINT release_text_new_pkey PRIMARY KEY (id)",
    "CREATE INDEX release_text_new_tsv ON local_search.release_text_new USING gin (tsv)",
    "DROP TABLE IF EXISTS local_search.release_text",
    "ALTER TABLE local_search.release_text_new RENAME TO release_text",
    "ALTER INDEX local_search.release_text_new_pkey RENAME TO release_text_pkey",
    "ALTER INDEX local_search.release_text_new_tsv RENAME TO release_text_tsv",
]
UPDATE = [
    "SET LOCAL enable_nestloop = off",           # hash joins: two sequential scans instead of random reads
    "SET LOCAL work_mem = '256MB'",
    "INSERT INTO local_search.release_text (id, tsv) "
    "SELECT r.id, local_search.tsv(r.name, 'A') || local_search.tsv(ac.name, 'B') "
    "FROM musicbrainz.release r JOIN musicbrainz.artist_credit ac ON ac.id = r.artist_credit "
    "WHERE r.last_updated > %(wm)s::timestamptz - interval '6 hours' "
    "ON CONFLICT (id) DO UPDATE SET tsv = EXCLUDED.tsv WHERE local_search.release_text.tsv IS DISTINCT FROM EXCLUDED.tsv",
    "DELETE FROM local_search.release_text t WHERE NOT EXISTS (SELECT 1 FROM musicbrainz.release r WHERE r.id = t.id)",
]
STATE = ("INSERT INTO local_search.state (k, v) VALUES ('watermark', %(wm)s), ('replication_sequence', %(seq)s), "
         "(%(kind)s, now()::text) ON CONFLICT (k) DO UPDATE SET v = EXCLUDED.v")


def log(*a):
    print(time.strftime("%Y-%m-%dT%H:%M:%S"), *a, flush=True)


def state(c):
    if c.execute("SELECT to_regclass('local_search.release_text')").fetchone()[0] is None:
        return None
    return dict(c.execute("SELECT k, v FROM local_search.state").fetchall())


def refresh(full=False):
    """Build (full) or update local_search.release_text. Holds an advisory lock; returns what it did."""
    with psycopg.connect(DSN, autocommit=True) as c:
        if not c.execute("SELECT pg_try_advisory_lock(hashtext('local_search.release_text'))").fetchone()[0]:
            return "busy"
        st = state(c)
        seq = str(c.execute("SELECT current_replication_sequence FROM musicbrainz.replication_control").fetchone()[0])
        if st is None or full:
            kind = "built"
        elif "built" not in st or c.execute("SELECT now() - %s::timestamptz > %s * interval '1 day'",
                                            (st["built"], REBUILD_DAYS)).fetchone()[0]:
            kind = "built"
        elif st.get("replication_sequence") != seq:
            kind = "updated"
        else:
            return "current"
        t0 = time.time()
        log("local_search: %s starting (replication sequence %s)" % (kind, seq))
        with c.transaction():
            c.execute("SET LOCAL statement_timeout = 0")
            wm = str(c.execute("SELECT max(last_updated) FROM musicbrainz.release").fetchone()[0])
            for s in (BUILD if kind == "built" else UPDATE):
                c.execute(s, {"wm": st.get("watermark") if st else wm} if "%(wm)s" in s else None)
            c.execute(STATE, {"wm": wm, "seq": seq, "kind": kind})
        log("local_search: %s in %.0f s" % (kind, time.time() - t0))
        return kind


def prewarm():
    """Read release_text and its GIN index into the OS page cache (fast when they are there already)."""
    with psycopg.connect(DSN, autocommit=True) as c:
        if state(c) is None or c.execute("SELECT to_regproc('local_search.pg_prewarm')").fetchone()[0] is None:
            return
        t0 = time.time()
        for rel in ["local_search.release_text", "local_search.release_text_tsv", "local_search.release_text_pkey"] + [x for x in PREWARM if x.strip()]:
            if c.execute("SELECT to_regclass(%s)", (rel.strip(),)).fetchone()[0] is not None:
                c.execute("SELECT local_search.pg_prewarm(%s::regclass, 'read')", (rel.strip(),))
        log("local_search: prewarm %.1f s" % (time.time() - t0))


def refresher():
    """Rebuild when missing (fresh import) or older than REBUILD_DAYS; update after each replication run
    (once the replication sequence has stopped moving for one check)."""
    last_seq, warmed = None, 0
    while True:
        try:
            if time.time() - warmed > PREWARM_EVERY:
                prewarm()
                warmed = time.time()
            with psycopg.connect(DSN, autocommit=True) as c:
                seq = c.execute("SELECT current_replication_sequence FROM musicbrainz.replication_control").fetchone()[0]
            if seq == last_seq and refresh() in ("built", "updated"):
                warmed = 0
            last_seq = seq
        except Exception:                            # noqa: BLE001  db restarting etc.: try again later
            log("local_search: refresh failed\n" + traceback.format_exc())
        time.sleep(REFRESH_EVERY)


# ---------------------------------------------------------------- HTTP
class H(BaseHTTPRequestHandler):
    def send(self, code, obj, headers=None):
        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        if u.path == "/health":
            try:
                with connect() as c:
                    st = state(c)
            except Exception as e:                   # noqa: BLE001
                st = {"error": type(e).__name__}
            return self.send(200, {"ok": True, "local_search": st})
        q = urllib.parse.parse_qs(u.query)
        if u.path.rstrip("/") != "/ws/2/release" or q.get("fmt", [""])[0] != "json" or "query" not in q:
            return self.send(501, {"error": "only release searches (fmt=json) are served here"})
        try:
            limit = int(q.get("limit", ["25"])[0])
        except ValueError:
            limit = 25
        try:
            offset = max(0, int(q.get("offset", ["0"])[0]))
        except ValueError:
            offset = 0
        try:
            p = parse(q["query"][0])
        except Unsupported as e:
            return self.send(501, {"error": "query shape not supported by the mirror: %s" % e})
        t0 = time.time()
        try:
            codes_only = (p["barcode"] or p["catno"]) and not (p["release"] or p["artist"] or p["free"])
            if codes_only and offset == 0:            # original path: lookups on the mirror's web service
                limit = max(1, min(MAXLIM, limit))
                with connect() as c:
                    ids = [r[1] for r in code_ids(c, p, limit)]
                    if not ids and TEXT_EMPTY_200:
                        return self.send_empty(c, 0)
                if not ids:                          # maybe newer than the mirror: nginx then asks musicbrainz.org
                    return self.send(404, {"error": "no release with that code in the mirror"})
                rels = [release(g) for g in ids]
                return self.send(200, {"created": "", "count": len(rels), "offset": 0, "releases": rels})
            if codes_only:
                return self.send(501, {"error": "offset is not supported for barcode / catno searches"})
            limit = max(1, min(TEXT_MAXLIM, limit))
            with connect() as c:
                if state(c) is None:
                    return self.send(503, {"error": "local search index is being built"})
                res = text_search(c, p, limit, offset)
                if res is None and TEXT_EMPTY_200:   # an empty answer, as musicbrainz.org would give
                    return self.send_empty(c, offset)
            if res is None:                          # 404: maybe newer than the mirror, nginx asks musicbrainz.org
                return self.send(404, {"error": "no matching release in the mirror"})
            count, rels = res
            log("search %.3f s, %d hits: %s" % (time.time() - t0, count, q["query"][0]))
            self.send(200, {"created": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime()),
                            "count": count, "offset": offset, "releases": rels})
        except Unsupported as e:
            return self.send(501, {"error": "query shape not supported by the mirror: %s" % e})
        except Exception as e:                       # noqa: BLE001  db down, mirror busy: nginx falls back
            log("error: " + traceback.format_exc())
            return self.send(503, {"error": "mirror lookup failed: " + type(e).__name__})

    def send_empty(self, c, offset):
        """No releases, as of the mirror's data date (see TEXT_EMPTY_200)."""
        st = state(c) or {}
        until = str(st.get("watermark") or "")[:10]
        return self.send(200, {"created": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime()), "count": 0,
                               "offset": offset, "releases": [], "mirror-data-until": until},
                         {"X-Mirror-Data-Until": until, "X-Accel-Expires": str(EMPTY_CACHE_S)})

    def log_message(self, fmt, *a):
        print("%s %s" % (self.address_string(), fmt % a), flush=True)


if __name__ == "__main__":
    if sys.argv[1:] == ["--rebuild"]:
        print(refresh(full=True))
        sys.exit(0)
    if sys.argv[1:] == ["--refresh"]:
        print(refresh())
        sys.exit(0)
    if os.environ.get("LOCAL_SEARCH_REFRESH", "1") == "1":
        threading.Thread(target=refresher, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", 5001), H).serve_forever()
