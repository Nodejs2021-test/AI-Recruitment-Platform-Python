from typing import List, Dict, Any
from app.services.ai.client import generate_json

class VideoInterviewGeneratorAgent:
    @staticmethod
    async def generate_next_question(
        job_title: str,
        job_description: str,
        cv_text: str,
        skills_with_ratings: List[Dict[str, Any]],
        round1_score: float,
        history: List[Dict[str, str]],
        time_greeting: str = "Hello"
    ) -> dict:
        if len(history) >= 8:
            return {
                "acknowledgement": "That's great. Thanks so much for sharing all of that with me today.",
                "nextQuestion": "That's all the questions I have. I appreciate your time, and we'll be in touch soon about the next steps. Have a great day!",
                "isFinished": True
            }

        history_text = "\n\n".join([
            f"Turn {i + 1}:\nInterviewer: \"{h.get('questionText', '')}\"\nCandidate: \"{h.get('answerText', '')}\""
            for i, h in enumerate(history)
        ])

        skills_str = ", ".join([f"{s.get('skill', '')} ({s.get('rating', 0)}/10)" for s in skills_with_ratings])

        prompt = f"""You are a friendly, professional AI-assisted technical interviewer conducting a structured video interview for a {job_title} role.
Write the exact words you would SAY OUT LOUD during this one-on-one conversation.
This is a spoken conversation, not a written questionnaire. It must sound natural, warm, and clear.

CANDIDATE & JOB CONTEXT:
- Targeted Job Role: {job_title}
- Job Description Summary: {job_description or 'N/A'}
- Candidate Resume Text: {cv_text or 'Experienced Software Developer'}
- Extracted Candidate Skills: {skills_str}
- Round 1 Assessment Score: {round1_score}%

INTERVIEW PROGRESSION (8 turns total):
1. Warm introduction: briefly disclose that you are the company's AI-assisted interviewer, then ask the candidate to introduce themselves. (Greeting: e.g. "{time_greeting}")
2. Project discussion: ask about their experience, how many projects they worked on, and their roles.
3. Challenge discussion: ask which project was the most challenging and why.
4. Roadblocks/difficulties faced.
5. Solving those challenges.
6. Technology choices: which technologies were used and why (relative to alternatives).
7. Basic/Intermediate Technical questions (probe their CV skills and roles).
8. Advanced Technical / Coding Logic prompt (always ask the candidate to write or walk through code/logic for something relevant to {job_title}). Use the word "write" or "code" in the question.

CONVERSATION HISTORY SO FAR:
{history_text if history else "No turns have taken place yet. This is Turn 1 (Opener)."}

YOUR TASK:
Determine which turn/stage of the interview we are at (the current turn is Turn {len(history) + 1}), analyze candidate's last answer, and generate response.
- If history is NOT empty, first acknowledge their last answer naturally (1 sentence, e.g. "That makes a lot of sense, scaling database writes can definitely be tricky.") before asking the next question.
- Keep acknowledgment and question short (1-2 sentences each).
- Be transparent that you are an AI-assisted interviewer in Turn 1; do not pretend to be a human hiring manager.
- Do NOT use markdown, emojis, parentheticals, or bullet points.

Return ONLY a valid JSON object:
{{
  "acknowledgement": "A brief friendly acknowledgment of last answer (empty string if Turn 1)",
  "nextQuestion": "The spoken words of the next question or follow-up question (Turn 1 includes greeting)",
  "isFinished": false
}}"""

        asked = {str(turn.get("questionText") or "").strip().lower() for turn in history}

        def validate(turn):
            question = str(turn.get("nextQuestion") or "").strip() if isinstance(turn, dict) else ""
            finished = isinstance(turn, dict) and turn.get("isFinished") is True
            if not question or (question.lower() in asked and not finished):
                return None
            return {
                "acknowledgement": str(turn.get("acknowledgement") or ""),
                "nextQuestion": question,
                "isFinished": finished,
            }

        return await generate_json(
            "interview_question", "You are a warm, professional human interviewer. Return pure JSON only.",
            prompt, validate, temperature=0.4,
        )
