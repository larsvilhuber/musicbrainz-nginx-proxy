-- Indexes the barcode and catalogue-number searches need; upstream has neither. A full re-import drops them.
-- CONCURRENTLY: don't run inside a transaction.
CREATE INDEX CONCURRENTLY IF NOT EXISTS local_release_idx_barcode ON musicbrainz.release (barcode);
CREATE INDEX CONCURRENTLY IF NOT EXISTS local_release_label_idx_catno_key ON musicbrainz.release_label
  (regexp_replace(lower(catalog_number::text), '[[:space:]./-]', '', 'g'));
