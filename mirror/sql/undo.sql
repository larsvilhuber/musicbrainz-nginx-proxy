-- Remove everything schema.sql, indexes.sql and the search service added. MusicBrainz data and upstream indexes are
-- untouched. Stop the service first (docker compose stop barcode-search).
DROP SCHEMA IF EXISTS local_search CASCADE;          -- release_text (+ indexes), state, functions, pg_prewarm extension
DROP INDEX CONCURRENTLY IF EXISTS musicbrainz.local_release_label_idx_catno_key;
DROP INDEX CONCURRENTLY IF EXISTS musicbrainz.local_release_idx_barcode;
