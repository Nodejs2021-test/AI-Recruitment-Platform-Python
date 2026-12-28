-- Phase 1 Non-Destructive Schema Sync Migration
-- Safe to run on an existing Supabase PostgreSQL database (uses IF NOT EXISTS).

-- 1. Candidates: membershipType used by auth, jobs, and candidates services
ALTER TABLE candidates
  ADD COLUMN IF NOT EXISTS "membershipType" VARCHAR(50) DEFAULT 'Non-Premium';

-- 2. Interviews: columns used by reminder & AI video interview services
ALTER TABLE interviews
  ADD COLUMN IF NOT EXISTS "interviewRound" VARCHAR(100),
  ADD COLUMN IF NOT EXISTS "interviewMode" VARCHAR(50) DEFAULT 'Online',
  ADD COLUMN IF NOT EXISTS venue TEXT,
  ADD COLUMN IF NOT EXISTS "additionalInstructions" TEXT,
  ADD COLUMN IF NOT EXISTS "candidateSlotId" INTEGER REFERENCES interview_slots(id) ON DELETE SET NULL,
  ADD COLUMN IF NOT EXISTS "interviewerEmail" VARCHAR(255),
  ADD COLUMN IF NOT EXISTS "timeZone" VARCHAR(100) NOT NULL DEFAULT 'UTC',
  ADD COLUMN IF NOT EXISTS "startAt" TIMESTAMP WITH TIME ZONE,
  ADD COLUMN IF NOT EXISTS "endAt" TIMESTAMP WITH TIME ZONE,
  ADD COLUMN IF NOT EXISTS "requestedById" INTEGER REFERENCES users(id) ON DELETE SET NULL,
  ADD COLUMN IF NOT EXISTS "requestedByEmail" VARCHAR(255),
  ADD COLUMN IF NOT EXISTS "respondedById" INTEGER REFERENCES users(id) ON DELETE SET NULL,
  ADD COLUMN IF NOT EXISTS "respondedAt" TIMESTAMP WITH TIME ZONE,
  ADD COLUMN IF NOT EXISTS "confirmedAt" TIMESTAMP WITH TIME ZONE,
  ADD COLUMN IF NOT EXISTS "approvalNotes" TEXT,
  ADD COLUMN IF NOT EXISTS "availabilityNote" TEXT,
  ADD COLUMN IF NOT EXISTS "proposedCandidateSlotId" INTEGER REFERENCES interview_slots(id) ON DELETE SET NULL,
  ADD COLUMN IF NOT EXISTS "proposedDate" VARCHAR(50),
  ADD COLUMN IF NOT EXISTS "proposedTimeSlot" VARCHAR(100),
  ADD COLUMN IF NOT EXISTS "proposedTimeZone" VARCHAR(100),
  ADD COLUMN IF NOT EXISTS "proposedStartAt" TIMESTAMP WITH TIME ZONE,
  ADD COLUMN IF NOT EXISTS "proposedEndAt" TIMESTAMP WITH TIME ZONE,
  ADD COLUMN IF NOT EXISTS "alternativeNotes" TEXT;

ALTER TABLE interview_slots
  ADD COLUMN IF NOT EXISTS "timeZone" VARCHAR(100) NOT NULL DEFAULT 'UTC',
  ADD COLUMN IF NOT EXISTS "startAt" TIMESTAMP WITH TIME ZONE,
  ADD COLUMN IF NOT EXISTS "endAt" TIMESTAMP WITH TIME ZONE;

-- 3. Reminder logs table
CREATE TABLE IF NOT EXISTS reminder_logs (
  id SERIAL PRIMARY KEY,
  "interviewId" INTEGER REFERENCES interviews(id) ON DELETE CASCADE,
  message TEXT,
  "sentBy" INTEGER REFERENCES users(id) ON DELETE SET NULL,
  status VARCHAR(50) NOT NULL,
  "sentAt" TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
);

-- 4. Prevent duplicate profile-level skills/ratings when applicationId IS NULL
CREATE UNIQUE INDEX IF NOT EXISTS candidate_skills_null_app_unique
  ON candidate_skills ("candidateId", "skillId")
  WHERE "applicationId" IS NULL;

CREATE UNIQUE INDEX IF NOT EXISTS skill_ratings_null_app_unique
  ON skill_ratings ("candidateId", "skillId")
  WHERE "applicationId" IS NULL;

-- 5. LangGraph workflow execution history
CREATE TABLE IF NOT EXISTS agent_workflow_runs (
  id SERIAL PRIMARY KEY,
  "workflowId" VARCHAR(36) UNIQUE NOT NULL,
  workflow VARCHAR(100) NOT NULL,
  "applicationId" INTEGER REFERENCES applications(id) ON DELETE SET NULL,
  "jobId" INTEGER REFERENCES jobs(id) ON DELETE SET NULL,
  "candidateId" INTEGER REFERENCES candidates(id) ON DELETE SET NULL,
  status VARCHAR(50) NOT NULL,
  "humanApproval" VARCHAR(50) NOT NULL DEFAULT 'NOT_REQUIRED',
  "humanNotes" TEXT,
  state JSONB NOT NULL DEFAULT '{}'::jsonb,
  history JSONB NOT NULL DEFAULT '[]'::jsonb,
  error TEXT,
  "createdAt" TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
  "updatedAt" TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_agent_workflow_runs_status
  ON agent_workflow_runs (status, "updatedAt" DESC);

CREATE INDEX IF NOT EXISTS idx_jobs_status_created
  ON jobs (status, "createdAt" DESC);

CREATE INDEX IF NOT EXISTS idx_applications_candidate_status
  ON applications ("candidateId", status);

CREATE INDEX IF NOT EXISTS idx_applications_job_status
  ON applications ("jobId", status);

CREATE INDEX IF NOT EXISTS idx_assessments_application_status
  ON assessments ("applicationId", status);

CREATE INDEX IF NOT EXISTS idx_audit_logs_timestamp
  ON audit_logs (timestamp DESC);

CREATE INDEX IF NOT EXISTS idx_interviews_application_status
  ON interviews ("applicationId", status);

CREATE UNIQUE INDEX IF NOT EXISTS idx_interviews_interviewer_schedule_unique
  ON interviews ("interviewerEmail", "startAt")
  WHERE status IN (
    'PENDING_APPROVAL', 'ACCEPTED', 'ALTERNATIVE_TIME_SUGGESTED',
    'RESCHEDULED', 'CONFIRMED', 'SCHEDULED'
  ) AND "interviewerEmail" IS NOT NULL AND "startAt" IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS idx_interviews_interviewer_proposed_schedule_unique
  ON interviews ("interviewerEmail", "proposedStartAt")
  WHERE status = 'ALTERNATIVE_TIME_SUGGESTED'
    AND "interviewerEmail" IS NOT NULL AND "proposedStartAt" IS NOT NULL;
