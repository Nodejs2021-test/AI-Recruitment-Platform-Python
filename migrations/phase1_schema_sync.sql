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
  ADD COLUMN IF NOT EXISTS "additionalInstructions" TEXT;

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
