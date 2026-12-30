-- local_search: text search for release title / artist credit on a MusicBrainz mirror without Solr.
-- Additive only. Undo: DROP SCHEMA local_search CASCADE;  (see mirror/README.md)
CREATE SCHEMA IF NOT EXISTS local_search;

-- Normalised words: lowercase, accents off (MusicBrainz's own functions), apostrophes dropped ("Don't" -> dont),
-- any other punctuation (ASCII and common Unicode) becomes a word break.
CREATE OR REPLACE FUNCTION local_search.norm(t text) RETURNS text
LANGUAGE sql IMMUTABLE PARALLEL SAFE STRICT AS $f$
  SELECT btrim(regexp_replace(
           translate(musicbrainz.mb_lower(musicbrainz.musicbrainz_unaccent(regexp_replace(t, '[''’ʼ`´]', '', 'g'))),
                     '–—‐‑‒―“”„«»‹›·•…、。・！？（），：；「」『』【】《》〈〉〜～＆／＋＝　',
                     '                                              '),
           '[[:punct:][:space:]]+', ' ', 'g'))
$f$;

-- Positional tsvector of those words, every lexeme carrying weight w (A = release title, B = artist credit).
CREATE OR REPLACE FUNCTION local_search.tsv(t text, w "char") RETURNS tsvector
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $f$
  SELECT coalesce(setweight(string_agg('''' || left(tok, 200) || ''':' || least(ord, 16383), ' ')::tsvector, w), ''::tsvector)
  FROM regexp_split_to_table(local_search.norm(t), ' ') WITH ORDINALITY AS x(tok, ord)
  WHERE tok <> ''
$f$;

-- Query side, same normalisation. phrase: consecutive words, restricted to weight w (NULL = any field).
CREATE OR REPLACE FUNCTION local_search.phrase_q(t text, w text) RETURNS tsquery
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $f$
  SELECT string_agg('''' || left(tok, 200) || '''' || coalesce(':' || w, ''), ' <-> ' ORDER BY ord)::tsquery
  FROM regexp_split_to_table(local_search.norm(t), ' ') WITH ORDINALITY AS x(tok, ord)
  WHERE tok <> ''
$f$;
-- all words, any order, any field (free-text queries)
CREATE OR REPLACE FUNCTION local_search.words_q(t text) RETURNS tsquery
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $f$
  SELECT string_agg('''' || left(tok, 200) || '''', ' & ')::tsquery
  FROM regexp_split_to_table(local_search.norm(t), ' ') AS x(tok)
  WHERE tok <> ''
$f$;
-- number of words (for scoring)
CREATE OR REPLACE FUNCTION local_search.nwords(t text) RETURNS int
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $f$
  SELECT count(*)::int FROM regexp_split_to_table(local_search.norm(t), ' ') AS x(tok) WHERE tok <> ''
$f$;

CREATE TABLE IF NOT EXISTS local_search.state (k text PRIMARY KEY, v text);

-- MusicBrainz partial date as text: 1987, 1987-11, 1987-11-02.
CREATE OR REPLACE FUNCTION local_search.mbdate(y smallint, m smallint, d smallint) RETURNS text
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $f$
  SELECT CASE WHEN y IS NOT NULL THEN
    lpad(y::text, 4, '0') || coalesce('-' || lpad(m::text, 2, '0') || coalesce('-' || lpad(d::text, 2, '0'), ''), '') END
$f$;

-- pg_prewarm (contrib): mb_barcode.py reads release_text and its GIN index into the OS page cache at start and
-- every few hours, so a search does not wait for the disk (matters on a spinning disk).
CREATE EXTENSION IF NOT EXISTS pg_prewarm WITH SCHEMA local_search;
