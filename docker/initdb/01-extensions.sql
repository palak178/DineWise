-- Runs once, on first initialisation of the data volume.
--
-- The pgvector/pgvector image ships the extension files but does not enable the extension;
-- `CREATE EXTENSION` is per-database and must still be issued. The compose healthcheck
-- asserts this succeeded, so a mis-pulled image fails fast rather than at first query.
CREATE EXTENSION IF NOT EXISTS vector;

-- Trigram matching, used as a fallback for fuzzy restaurant-name lookup when exact and
-- full-text matching both miss (e.g. a user typing "Zuni Cafe" for "Zuni Café").
CREATE EXTENSION IF NOT EXISTS pg_trgm;
