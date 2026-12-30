from typing import List, Dict
from app.services.ai.client import generate_json

_REQUIRED_FIELDS = (
    "technicalKnowledge", "communicationSkills", "confidenceLevel", "problemSolvingAbility",
    "overallPerformance", "recommendation",
)


def _validate(report):
    return report if isinstance(report, dict) and all(report.get(field) for field in _REQUIRED_FIELDS) else None


class VideoInterviewEvaluatorAgent:
    @staticmethod
    async def evaluate(
        job_title: str,
        job_description: str,
        cv_text: str,
        round1_score: float,
        responses: List[Dict[str, str]]
    ) -> dict:
        dialog_str = "\n\n".join([
            f"{i + 1}. Q: {r.get('questionText', '')}\n   A: {r.get('answerText', '')}"
            for i, r in enumerate(responses)
        ])

        prompt = f"""You are an expert AI recruiter evaluating a candidate's Round 2 Video Interview responses.

Job Title: {job_title}
Job Description: {job_description}

Candidate CV/Resume Text:
{cv_text}

Round 1 Skill Assessment Score: {round1_score}%

Round 2 Interview Dialog:
{dialog_str}

Please analyze the candidate's responses comprehensively.
Return ONLY a valid JSON object with the exact structure:
{{
  "technicalKnowledge": "Short evaluation of technical knowledge (score out of 10, e.g., '8/10: Candidate demonstrated strong concept understanding...')",
  "communicationSkills": "Short evaluation of communication clarity and presentation (score out of 10, e.g., '7/10: Clear communication but occasional pauses...')",
  "confidenceLevel": "Short evaluation of confidence, maturity, and response assertiveness (score out of 10, e.g., '9/10: Very confident...')",
  "problemSolvingAbility": "Short evaluation of analytical skills and handling challenges (score out of 10, e.g., '8/10...')",
  "overallPerformance": "Summary paragraph of overall performance",
  "strengths": ["Identify 2-3 specific strengths based on their answers"],
  "areasForImprovement": ["Identify 1-2 constructive areas for improvement"],
  "recommendation": "Recommended" or "Not Recommended" (Must choose one of these exact strings)
}}"""

        return await generate_json(
            "interview_evaluation", "You evaluate video interview responses and return structured JSON reports.",
            prompt, _validate, temperature=0.3,
        )
