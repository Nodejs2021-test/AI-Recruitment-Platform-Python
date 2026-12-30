import json
from typing import Any, Dict, List, Optional
from app.services.ai.client import generate_json


def _validate(report: Any) -> Optional[dict]:
    if not isinstance(report, dict) or not isinstance(report.get("strengths"), list) or not report.get("detailedFeedback"):
        return None
    return {**report, "areasForImprovement": report.get("areasForImprovement") or []}


async def generate_test_report_analysis(
    job_title: str,
    job_description: str,
    required_skills: List[str],
    cv_skills: List[str],
    skill_ratings: List[Dict[str, Any]],
    test_results: List[Any],
    final_score: float,
    skill_scores: Dict[str, float]
) -> dict:
    incorrect_answers = []
    for r in (test_results or []):
        if isinstance(r, dict) and not r.get("isCorrect", True):
            incorrect_answers.append(
                f"- Skill: {r.get('skill')}, Question: {r.get('questionText')}, Candidate Answer: {r.get('selected')}, Correct Answer: {r.get('correct')}"
            )

    prompt = f"""You are an expert AI Recruitment Specialist & Senior Technical Evaluator.
Given a candidate's multiple-choice test performance, CV skills, and job requirements, generate a concise skill-wise analysis.

JOB & CANDIDATE CONTEXT:
- Job Title: {job_title}
- Job Description: {job_description or 'N/A'}
- Required Job Skills: {json.dumps(required_skills)}
- Candidate CV Extracted Skills: {json.dumps(cv_skills)}
- Candidate Self-Rated Skills: {json.dumps(skill_ratings)}
- Overall Test Score: {final_score}%
- Skill Scores Breakdown: {json.dumps(skill_scores)}
- Incorrect Test Answers:
{chr(10).join(incorrect_answers) if incorrect_answers else 'None (Perfect score)'}

TASK:
1. Provide a skill-wise performance analysis with specific "strengths" and "areasForImprovement" (weaknesses).
2. Provide a 2-3 sentence overview of candidate performance in "detailedFeedback".

Return ONLY a valid JSON object matching this schema:
{{
  "strengths": ["List 2-4 key technical strengths demonstrated"],
  "areasForImprovement": ["List 2-4 key areas needing improvement based on test & CV gaps"],
  "detailedFeedback": "Clear 2-3 sentence overview of candidate performance."
}}"""

    return await generate_json(
        "test_report", "You evaluate test performance and output JSON skill analysis.", prompt, _validate, temperature=0.3,
    )
