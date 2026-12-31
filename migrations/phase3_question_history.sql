-- Phase 3: history of assessment questions, so that no question is given to two candidates.
-- Adds one new table; nothing existing is changed. Safe to run more than once.
-- It holds no candidate details and is kept when an account is deleted.
-- Undo with: DROP TABLE IF EXISTS question_history;

CREATE TABLE IF NOT EXISTS question_history (
  id BIGSERIAL PRIMARY KEY,
  fingerprint VARCHAR(64) NOT NULL UNIQUE,
  "skillKey" VARCHAR(100) NOT NULL,
  topic VARCHAR(150),
  "questionText" TEXT NOT NULL,
  "createdAt" TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_question_history_skill
  ON question_history ("skillKey");

-- Only the backend (service role) may read or write it.
ALTER TABLE question_history ENABLE ROW LEVEL SECURITY;
