-- Additive execution persistence only; neither table is an execution producer.
CREATE TABLE semantic_execution_admissions (
    evaluation_id TEXT PRIMARY KEY NOT NULL,
    claim_id TEXT NOT NULL,
    revision_id TEXT NOT NULL,
    evidence_version INTEGER NOT NULL CHECK (evidence_version > 0),
    expected_status TEXT CHECK (expected_status IN ('NEED_INFO', 'HUMAN_REVIEW')),
    expected_state_version INTEGER NOT NULL CHECK (expected_state_version > 0),
    admitted_at TEXT NOT NULL,
    selected_j1_evaluation_id TEXT,
    retry_evaluation_id TEXT,
    admission_json TEXT NOT NULL CHECK (json_valid(admission_json)),
    UNIQUE (claim_id, evaluation_id),
    FOREIGN KEY (claim_id, evaluation_id, evidence_version)
        REFERENCES evaluations(claim_id, evaluation_id, evidence_version),
    FOREIGN KEY (claim_id, revision_id, evidence_version)
        REFERENCES claim_revisions(claim_id, revision_id, evidence_version),
    FOREIGN KEY (claim_id, selected_j1_evaluation_id)
        REFERENCES semantic_execution_captures(claim_id, evaluation_id),
    FOREIGN KEY (claim_id, retry_evaluation_id, evidence_version)
        REFERENCES evaluations(claim_id, evaluation_id, evidence_version),
    CHECK (retry_evaluation_id IS NULL OR retry_evaluation_id <> evaluation_id)
) STRICT;

CREATE TABLE semantic_execution_captures (
    evaluation_id TEXT PRIMARY KEY NOT NULL,
    claim_id TEXT NOT NULL,
    completed_at TEXT NOT NULL,
    capture_json TEXT NOT NULL CHECK (json_valid(capture_json)),
    UNIQUE (claim_id, evaluation_id),
    FOREIGN KEY (claim_id, evaluation_id)
        REFERENCES semantic_execution_admissions(claim_id, evaluation_id)
) STRICT;

CREATE TRIGGER execution_admissions_no_update BEFORE UPDATE ON semantic_execution_admissions
BEGIN
    SELECT RAISE(ABORT, 'Execution admission is immutable.');
END;
CREATE TRIGGER execution_admissions_no_delete BEFORE DELETE ON semantic_execution_admissions
BEGIN
    SELECT RAISE(ABORT, 'Execution admission is immutable.');
END;
CREATE TRIGGER execution_admissions_no_replace BEFORE INSERT ON semantic_execution_admissions
WHEN EXISTS (SELECT 1 FROM semantic_execution_admissions WHERE evaluation_id=NEW.evaluation_id)
BEGIN
    SELECT RAISE(ABORT, 'Execution admission is immutable.');
END;
CREATE TRIGGER execution_captures_no_update BEFORE UPDATE ON semantic_execution_captures
BEGIN
    SELECT RAISE(ABORT, 'Execution capture is immutable.');
END;
CREATE TRIGGER execution_captures_no_delete BEFORE DELETE ON semantic_execution_captures
BEGIN
    SELECT RAISE(ABORT, 'Execution capture is immutable.');
END;
CREATE TRIGGER execution_captures_no_replace BEFORE INSERT ON semantic_execution_captures
WHEN EXISTS (SELECT 1 FROM semantic_execution_captures WHERE evaluation_id=NEW.evaluation_id)
BEGIN
    SELECT RAISE(ABORT, 'Execution capture is immutable.');
END;

CREATE TRIGGER admitted_evaluations_no_metadata_update BEFORE UPDATE ON evaluations
WHEN EXISTS (SELECT 1 FROM semantic_execution_admissions WHERE evaluation_id=OLD.evaluation_id)
AND (NEW.evaluation_id IS NOT OLD.evaluation_id
    OR NEW.claim_id IS NOT OLD.claim_id
    OR NEW.evidence_version IS NOT OLD.evidence_version
    OR NEW.evaluation_run_id IS NOT OLD.evaluation_run_id
    OR NEW.question_kind IS NOT OLD.question_kind
    OR NEW.question_revision IS NOT OLD.question_revision
    OR NEW.model_version IS NOT OLD.model_version
    OR NEW.expected_status IS NOT OLD.expected_status
    OR NEW.expected_state_version IS NOT OLD.expected_state_version
    OR NEW.started_at IS NOT OLD.started_at
    OR NEW.input_snapshot_json IS NOT OLD.input_snapshot_json)
BEGIN
    SELECT RAISE(ABORT, 'Admitted evaluation metadata is immutable.');
END;
CREATE TRIGGER admitted_evaluations_no_delete BEFORE DELETE ON evaluations
WHEN EXISTS (SELECT 1 FROM semantic_execution_admissions WHERE evaluation_id=OLD.evaluation_id)
BEGIN
    SELECT RAISE(ABORT, 'Admitted evaluation is immutable.');
END;
CREATE TRIGGER admitted_evaluations_no_replace BEFORE INSERT ON evaluations
WHEN EXISTS (SELECT 1 FROM semantic_execution_admissions WHERE evaluation_id=NEW.evaluation_id)
BEGIN
    SELECT RAISE(ABORT, 'Admitted evaluation is immutable.');
END;
