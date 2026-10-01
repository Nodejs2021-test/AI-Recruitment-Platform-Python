import logging
from app.services.ai.client import get_ai_client, MODEL_NAME

logger = logging.getLogger("agent.rejection_feedback")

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

    try:
        client = get_ai_client()
        logger.info(f"[AGENT: RejectionFeedback] Generating coaching feedback with {MODEL_NAME}...")

        response = await client.chat.completions.create(
            model=MODEL_NAME,
            temperature=0.5,
            messages=[
                {"role": "system", "content": "You write constructive career feedback reports for rejected applicants using clean Markdown."},
                {"role": "user", "content": prompt}
            ]
        )
        return (response.choices[0].message.content or "").strip()
    except Exception as err:
        logger.error(f"[AGENT: RejectionFeedback] Feedback generation failed: {err}")
        return """- Technical depth in core requirements -> Recommended to build end-to-end fullstack projects.
- Practical problem solving -> Practice timed algorithmic and real-world architecture scenarios.
- Framework best practices -> Review official documentation and modern coding standards."""
