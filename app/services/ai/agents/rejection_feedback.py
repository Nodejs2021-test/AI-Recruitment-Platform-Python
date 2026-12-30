from app.services.ai.client import generate_text

async def generate_rejection_feedback(
    job_title: str,
    job_description: str,
    required_skills: str,
    skill_ratings: str,
    assessment_context: str
) -> str:
    prompt = f"""You are an expert technical recruiter and career coach. Write short, personalized, and constructive feedback for a candidate who was not selected for the job.
JOB TITLE: {job_title}
JOB DESCRIPTION: {job_description}
REQUIRED SKILLS: {required_skills}
CANDIDATE SKILLS & SELF-RATINGS: {skill_ratings}
TECHNICAL ASSESSMENT CONTEXT: {assessment_context}

Provide exactly 4-6 concise bullet points (each starting with a bullet point character like "- "). Each bullet point MUST be a single line, concise, and easy to read (no long paragraphs, no sections or headers).
Avoid any introductory or concluding text. Focus ONLY on key skill gaps and improvement suggestions.

Format:
- [Short gap / observation] -> [Concise recommendation]"""

    return await generate_text(
        "rejection_feedback",
        "You write constructive career feedback reports for rejected applicants using clean Markdown.",
        prompt, temperature=0.5,
    )
