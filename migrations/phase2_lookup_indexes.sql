-- Phase 2: lookup indexes (DRAFT - review before running; nothing runs this automatically).
-- Adds indexes only: no table, column or row is changed. Safe to run more than once.
-- Building an index briefly blocks writes to its table, so prefer a quiet moment.
-- Undo any of them with: DROP INDEX IF EXISTS <index name>;

CREATE INDEX IF NOT EXISTS idx_questions_assessment
  ON questions ("assessmentId");

CREATE INDEX IF NOT EXISTS idx_answers_assessment
  ON answers ("assessmentId");

CREATE INDEX IF NOT EXISTS idx_results_application
  ON results ("applicationId");

CREATE INDEX IF NOT EXISTS idx_candidate_status_logs_application
  ON candidate_status_logs ("applicationId");

CREATE INDEX IF NOT EXISTS idx_resumes_candidate
  ON resumes ("candidateId");

CREATE INDEX IF NOT EXISTS idx_interview_slots_candidate_status
  ON interview_slots ("candidateId", status);

CREATE INDEX IF NOT EXISTS idx_reminder_logs_interview
  ON reminder_logs ("interviewId");
