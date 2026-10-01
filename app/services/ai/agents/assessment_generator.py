import logging
import json
from typing import List, Dict, Any, Optional
from app.services.ai.client import get_ai_client, MODEL_NAME
from app.services.ai.parser import clean_and_parse_json

logger = logging.getLogger("agent.assessment_generator")

async def generate_single_question(
    skills_with_ratings: List[Dict[str, Any]],
    target_skill: str,
    question_index: int,
    previous_questions: List[str] = None,
    experience_years: Optional[int] = None,
    job: Optional[Dict[str, Any]] = None
) -> dict:
    client = get_ai_client()
    previous_questions = previous_questions or []
    
    skill_info = next((s for s in skills_with_ratings if s.get("skill", "").lower() == target_skill.lower()), {"skill": target_skill, "rating": 4})
    rating = skill_info.get("rating", 4)
    difficulty = "Easy" if rating <= 2 else ("Medium" if rating <= 4 else "Hard")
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
        response = await client.chat.completions.create(
            model=MODEL_NAME,
            temperature=0.3,
            messages=[
                {"role": "system", "content": "You generate technical assessment questions in pure JSON. Return only 1 JSON object."},
                {"role": "user", "content": prompt}
            ]
        )
        content = response.choices[0].message.content or "{}"
        parsed = clean_and_parse_json(content)
        if isinstance(parsed, dict) and parsed.get("questionText") and isinstance(parsed.get("options"), list):
            return parsed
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

async def generate_questions(
    skills_with_ratings: List[Dict[str, Any]],
    previous_questions: List[str] = None,
    experience_years: Optional[int] = None,
    job: Optional[Dict[str, Any]] = None
) -> List[dict]:
    client = get_ai_client()
    previous_questions = previous_questions or []
    skills_context = ", ".join([f"{s.get('skill')} (rating: {s.get('rating')}/5 stars)" for s in skills_with_ratings])
    
    prompt = f"""You are an expert technical recruitment assessment generator. Generate exactly 10 UNIQUE multiple-choice questions distributed across: {skills_context}.
{"Previous questions to avoid: " + json.dumps(previous_questions) if previous_questions else ""}

Return ONLY a valid JSON array of 10 objects:
[
  {{
    "questionText": "Question text?",
    "options": ["A", "B", "C", "D"],
    "correctAnswer": "A",
    "explanation": "Why A is correct",
    "skill": "skill_name",
    "difficulty": "Medium",
    "isLogical": false,
    "timeLimitSeconds": 0,
    "requiresWhiteboard": false
  }}
]"""

    try:
        response = await client.chat.completions.create(
            model=MODEL_NAME,
            temperature=0.3,
            messages=[
                {"role": "system", "content": "You generate assessment questions in pure JSON array format."},
                {"role": "user", "content": prompt}
            ]
        )
        content = response.choices[0].message.content or "[]"
        questions = clean_and_parse_json(content)
        if isinstance(questions, list) and len(questions) > 0:
            return questions[:10]
    except Exception as err:
        logger.error(f"[AGENT: AssessmentGenerator] 10 questions gen failed: {err}")

    # Fallback to generating 10 questions individually
    result = []
    for i in range(1, 11):
        skill = skills_with_ratings[(i - 1) % len(skills_with_ratings)].get("skill", "General") if skills_with_ratings else "General"
        q = await generate_single_question(skills_with_ratings, skill, i, previous_questions, experience_years, job)
        result.append(q)
    return result
