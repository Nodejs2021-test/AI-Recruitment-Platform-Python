import logging
import json
import re
from typing import List, Dict, Any
from app.services.ai.client import get_ai_client, MODEL_NAME
from app.services.ai.parser import clean_and_parse_json

logger = logging.getLogger("agent.assessment_evaluator")

def normalize_answer_string(val: str) -> str:
    if not val:
        return ""
    val = val.strip().lower()
    val = re.sub(r'^["\'`]|["\'`]$', '', val)
    val = re.sub(r'\.$', '', val)
    val = re.sub(r'\s+', ' ', val)
    return val

def is_answer_correct(selected: str, correct: str) -> bool:
    if not selected or not correct:
        return False
    s = normalize_answer_string(selected)
    c = normalize_answer_string(correct)
    if s == c:
        return True
    if s and c and (s.startswith(c) or c.startswith(s)):
        return True
    return False

async def evaluate_assessment(
    skills_with_ratings: List[Dict[str, Any]],
    questions: List[Dict[str, Any]],
    answers: List[Dict[str, Any]]
) -> dict:
    detailed_results = []
    for q in questions:
        q_id = q.get("id")
        ans = next((a for a in answers if a.get("questionId") == q_id), None)
        selected = ans.get("selectedOption", "") if ans else ""
        correct = q.get("correctAnswer", "")
        correct_flag = is_answer_correct(selected, correct)

        detailed_results.append({
            "questionText": q.get("questionText", ""),
            "skill": q.get("skill", "General"),
            "difficulty": q.get("difficulty", "Medium"),
            "selected": selected,
            "correct": correct,
            "isCorrect": correct_flag
        })

    skill_questions_count = {}
    skill_correct_count = {}

    for res in detailed_results:
        skill = res["skill"]
        skill_questions_count[skill] = skill_questions_count.get(skill, 0) + 1
        if res["isCorrect"]:
            skill_correct_count[skill] = skill_correct_count.get(skill, 0) + 1

    skill_scores = {}
    for skill, total in skill_questions_count.items():
        corr = skill_correct_count.get(skill, 0)
        skill_scores[skill] = round((corr / max(1, total)) * 100)

    total_correct = sum(1 for r in detailed_results if r["isCorrect"])
    total_q = max(1, len(questions))
    final_score = round((total_correct / total_q) * 100)
    recommendation = "SHORTLIST" if final_score >= 70 else ("REVIEW" if final_score >= 50 else "REJECT")

    feedback = {
        "strengths": ["Demonstrated competency in core concepts."],
        "weaknesses": ["Improvement needed in missed problem domains."],
        "detailedFeedback": f"Candidate achieved {final_score}% on the technical assessment.",
        "recommendation": recommendation
    }

    try:
        client = get_ai_client()
        logger.info(f"[AGENT: AssessmentEvaluator] Analyzing performance with {MODEL_NAME}...")

        prompt = f"""You are an expert technical interviewer evaluating a candidate's multiple-choice test.
Given their answers, provide a deep analysis.
Test results:
{json.dumps(detailed_results, indent=2)}
Overall Score: {final_score}%

Return ONLY a valid JSON object:
{{
  "strengths": ["Identify 2-3 specific technical strengths"],
  "weaknesses": ["Identify 1-2 specific areas for improvement"],
  "detailedFeedback": "A short paragraph summarizing their technical competency",
  "recommendation": "SHORTLIST" or "REVIEW" or "REJECT" (use exact strings: >=70 SHORTLIST, >=50 REVIEW, else REJECT)
}}"""

        response = await client.chat.completions.create(
            model=MODEL_NAME,
            temperature=0.3,
            messages=[
                {"role": "system", "content": "You evaluate test performance and return pure JSON."},
                {"role": "user", "content": prompt}
            ]
        )
        content = response.choices[0].message.content or "{}"
        parsed = clean_and_parse_json(content)
        if isinstance(parsed, dict) and "strengths" in parsed:
            feedback = parsed
    except Exception as err:
        logger.error(f"[AGENT: AssessmentEvaluator] AI feedback generation failed: {err}")

    final_rec = feedback.get("recommendation", recommendation)
    return {
        "finalScore": final_score,
        "skillScores": skill_scores,
        "recommendation": final_rec,
        "detailedResults": {
            "answers": detailed_results,
            "strengths": feedback.get("strengths", []),
            "weaknesses": feedback.get("weaknesses", []),
            "detailedFeedback": feedback.get("detailedFeedback", "")
        }
    }
