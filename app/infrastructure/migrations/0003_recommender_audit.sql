-- Governed recommendations on PostgreSQL. RAG needs no table of its own: its
-- policies, assessments and review cases use the existing tables, and its
-- retained text is sealed in protected_content like any other case.

-- Pseudonymized decision evidence (HMAC identifiers, counts and the applied
-- re-ranking parameters). It holds no profile content, so it is not sealed.
CREATE TABLE recommender_audit (
    assessment_id text PRIMARY KEY REFERENCES assessments (assessment_id),
    metadata_json text NOT NULL,
    metadata_sha256 char(64) NOT NULL CHECK (metadata_sha256 ~ '^[0-9a-f]{64}$')
);

-- One row per monitored recommendation. The sequence is assigned by the
-- service under the audit lock, so the runtime role needs no sequence grant.
CREATE TABLE recommender_monitor_observations (
    sequence bigint PRIMARY KEY CHECK (sequence > 0),
    monitor_version text NOT NULL,
    recommender_version text NOT NULL,
    window_json text NOT NULL,
    control_json text NOT NULL,
    completed_json text
);

DO $$
DECLARE
    name text;
BEGIN
    FOREACH name IN ARRAY ARRAY[
        'recommender_audit', 'recommender_monitor_observations'
    ] LOOP
        EXECUTE format(
            'CREATE TRIGGER %I BEFORE UPDATE OR DELETE ON %I '
            'FOR EACH ROW EXECUTE FUNCTION governance_reject_change()',
            name || '_append_only', name
        );
        EXECUTE format(
            'CREATE TRIGGER %I BEFORE TRUNCATE ON %I '
            'FOR EACH STATEMENT EXECUTE FUNCTION governance_reject_change()',
            name || '_no_truncate', name
        );
    END LOOP;
END;
$$;
