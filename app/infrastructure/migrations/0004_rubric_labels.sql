-- Optional rubric codes of a resolution (ADR 0014). They are positions and closed
-- codes without generated or reviewer text, so they are not sealed and outlive
-- the protected content. Earlier resolutions keep NULL.
ALTER TABLE review_resolutions
    ADD COLUMN rubric_labels_json text,
    ADD CONSTRAINT review_resolutions_expiry_without_labels
        CHECK (rubric_labels_json IS NULL OR outcome <> 'expired');
