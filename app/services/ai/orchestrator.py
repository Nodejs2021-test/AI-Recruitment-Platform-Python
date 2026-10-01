from app.services.ai.agents.resume_parser import parse_resume
from app.services.ai.agents.job_description import parse_job_description
from app.services.ai.agents.talent_match import analyze_resume
from app.services.ai.agents.assessment_generator import generate_questions, generate_single_question
from app.services.ai.agents.assessment_evaluator import evaluate_assessment
from app.services.ai.agents.test_report import generate_test_report_analysis
from app.services.ai.agents.rejection_feedback import generate_rejection_feedback
from app.services.ai.agents.resume_optimizer import analyze_and_match_resume, generate_optimized_resume
from app.services.ai.agents.video_interview_generator import VideoInterviewGeneratorAgent
from app.services.ai.agents.video_interview_evaluator import VideoInterviewEvaluatorAgent

class AIService:
    parse_resume = staticmethod(parse_resume)
    generate_questions = staticmethod(generate_questions)
    generate_single_question = staticmethod(generate_single_question)
    evaluate_assessment = staticmethod(evaluate_assessment)
    generate_test_report_analysis = staticmethod(generate_test_report_analysis)
    generate_job_from_jd = staticmethod(parse_job_description)
    analyze_resume = staticmethod(analyze_resume)
    generate_rejection_feedback = staticmethod(generate_rejection_feedback)
    analyze_and_match_resume = staticmethod(analyze_and_match_resume)
    generate_optimized_resume = staticmethod(generate_optimized_resume)
    generate_video_interview_questions = staticmethod(VideoInterviewGeneratorAgent.generate_questions)
    generate_video_interview_next_question = staticmethod(VideoInterviewGeneratorAgent.generate_next_question)
    evaluate_video_interview = staticmethod(VideoInterviewEvaluatorAgent.evaluate)
