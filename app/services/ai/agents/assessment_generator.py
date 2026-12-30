import logging
import json
from typing import List, Dict, Any, Optional
from app.services.ai.client import get_ai_client, MODEL_NAME
from app.services.ai.agents.assessment_evaluator import normalize_answer_string
from app.services.ai.parser import clean_and_parse_json

logger = logging.getLogger("agent.assessment_generator")

def validate_question(question: Any, skill: str, difficulty: str) -> Optional[dict]:
    """Return a usable question, or None if a candidate could never answer it correctly."""
    if not isinstance(question, dict) or not question.get("questionText") or not isinstance(question.get("options"), list):
        return None
    options = list(dict.fromkeys(str(option).strip() for option in question["options"] if str(option).strip()))
    answer = normalize_answer_string(str(question.get("correctAnswer") or ""))
    matching = [option for option in options if normalize_answer_string(option) == answer]
    if len(options) < 2 or len(matching) != 1:
        return None
    return {
        **question,
        "options": options,
        "correctAnswer": matching[0],
        "skill": str(question.get("skill") or skill)[:100],
        "difficulty": str(question.get("difficulty") or difficulty)[:50],
    }

async def generate_single_question(
    skills_with_ratings: List[Dict[str, Any]],
    target_skill: str,
    question_index: int,
    previous_questions: List[str] = None,
    experience_years: Optional[int] = None,
    job: Optional[Dict[str, Any]] = None
) -> dict:
    previous_questions = previous_questions or []

    skill_info = next((s for s in skills_with_ratings if s.get("skill", "").lower() == target_skill.lower()), {"skill": target_skill, "rating": 4})
    rating = skill_info.get("rating", 6)
    difficulty = "Easy" if rating <= 4 else ("Medium" if rating <= 8 else "Hard")
    is_logical = question_index in (3, 7)

    prev_context = ""
    if previous_questions:
        prev_context = f"\nDO NOT repeat or generate similar questions to these already asked:\n{json.dumps(previous_questions[-15:])}\n"

    job_context = f"Tailor to job role: {job.get('title', 'Software Engineer')}." if job else ""

    prompt = f"""You are a technical recruitment test generator. Generate EXACTLY 1 unique multiple-choice question for skill: "{target_skill}" (Difficulty: {difficulty}).
{job_context}
{prev_context}
RULES:
1. Question must evaluate practical knowledge or core concepts of "{target_skill}".
2. {"Make this a logical/problem-solving question requiring code/whiteboard design." if is_logical else "Standard conceptual/practical multiple choice question."}
3. Provide 4 distinct options and 1 exact matching correctAnswer.

Return ONLY a valid single JSON object matching this schema (no markdown, no arrays):
{{
  "questionText": "Question text here?",
  "options": ["Option A", "Option B", "Option C", "Option D"],
  "correctAnswer": "Exact matching string of correct option",
  "explanation": "Brief explanation of why it is correct",
  "skill": "{target_skill}",
  "difficulty": "{difficulty}",
  "isLogical": {str(is_logical).lower()},
  "timeLimitSeconds": {120 if is_logical else 0},
  "requiresWhiteboard": {str(is_logical).lower()}
}}"""

    try:
        client = get_ai_client()
        response = await client.chat.completions.create(
            model=MODEL_NAME,
            temperature=0.3,
            messages=[
                {"role": "system", "content": "You generate technical assessment questions in pure JSON. Return only 1 JSON object."},
                {"role": "user", "content": prompt}
            ]
        )
        content = response.choices[0].message.content or "{}"
        question = validate_question(clean_and_parse_json(content), target_skill, difficulty)
        if question:
            return question
        logger.warning(f"[AGENT: AssessmentGenerator] Discarded an unusable question for {target_skill} (index {question_index})")
    except Exception as err:
        logger.error(f"[AGENT: AssessmentGenerator] Single question gen failed for {target_skill} (index {question_index}): {err}")

    # Fallback
    return {
        "questionText": f"What is a foundational best practice when working with {target_skill}?",
        "options": [
            f"Ensuring modular architecture and clean separation of concerns in {target_skill}",
            "Disabling runtime error handling and unit tests",
            "Hardcoding database connection credentials directly in the client",
            "Skipping code reviews and deployment pipelines"
        ],
        "correctAnswer": f"Ensuring modular architecture and clean separation of concerns in {target_skill}",
        "explanation": f"Modular design and separation of concerns are critical engineering principles in {target_skill}.",
        "skill": target_skill,
        "difficulty": difficulty,
        "isLogical": is_logical,
        "timeLimitSeconds": 120 if is_logical else 0,
        "requiresWhiteboard": is_logical
    }
