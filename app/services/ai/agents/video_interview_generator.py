import logging
from typing import List, Dict, Any
from app.services.ai.client import get_ai_client, MODEL_NAME
from app.services.ai.parser import clean_and_parse_json

logger = logging.getLogger("agent.video_interview_generator")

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

        try:
            client = get_ai_client()
            logger.info(f"[AGENT: VideoInterviewGenerator] Generating turn {len(history) + 1} with {MODEL_NAME}...")

            response = await client.chat.completions.create(
                model=MODEL_NAME,
                temperature=0.4,
                messages=[
                    {"role": "system", "content": "You are a warm, professional human interviewer. Return pure JSON only."},
                    {"role": "user", "content": prompt}
                ]
            )
            content = response.choices[0].message.content or "{}"
            parsed = clean_and_parse_json(content)
            if isinstance(parsed, dict) and parsed.get("nextQuestion"):
                return {
                    "acknowledgement": parsed.get("acknowledgement", ""),
                    "nextQuestion": parsed.get("nextQuestion", ""),
                    "isFinished": bool(parsed.get("isFinished", False))
                }
        except Exception as err:
            logger.error(f"[AGENT: VideoInterviewGenerator] Dynamic question generation error: {err}")

        fallbacks = [
            f"{time_greeting}! Thanks for making the time today. I'm your AI-assisted interviewer for this {job_title} role. To get started, could you tell me a bit about yourself and your background?",
            "Great. Roughly how many projects have you worked on so far, and what kind of projects were they?",
            "Out of all of those, which one was the most challenging for you, and what made it so tough?",
            "Okay, so what were the biggest difficulties you actually ran into on that project?",
            "And how did you go about solving those challenges?",
            "Tell me a bit more about your own role there. What were you personally responsible for?",
            "Which technologies did you use on that project, and why did you pick those over the alternatives?",
            f"Last one from me. Could you write out or walk me through the code and logic you'd use for a core piece of a {job_title} project?",
        ]

        idx = len(history)
        is_finished = idx >= len(fallbacks) - 1
        ack = "Got it, that's helpful to know." if idx > 0 else ""
        next_q = fallbacks[idx] if idx < len(fallbacks) else "That's all the questions I have. Thank you for your time today!"

        return {
            "acknowledgement": ack,
            "nextQuestion": next_q,
            "isFinished": is_finished
        }

    @staticmethod
    async def generate_questions(
        job_title: str,
        job_description: str,
        cv_text: str,
        skills_with_ratings: List[Dict[str, Any]],
        round1_score: float
    ) -> List[str]:
        return [
            f"So, to get us started, can you tell me a little about yourself and how you got into working as a {job_title}?",
            "That's great. Roughly how many projects have you worked on so far, and what kind of projects were they?",
            "Out of all of those, which one was the most challenging for you, and what made it so tough?",
            "Okay, so what were the biggest difficulties you actually ran into on that project?",
            "And how did you go about solving those challenges?",
            "Tell me a bit more about your own role there. What were you personally responsible for?",
            "Which technologies did you use on that project, and why did you pick those over the alternatives?",
            f"Last one from me. Could you write out or walk me through the code and logic you'd use for a core piece of a {job_title} project?",
        ]
