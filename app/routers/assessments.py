from fastapi import APIRouter, Depends, Request, Query, status
from typing import Optional
from app.core.security import require_role, get_current_user, get_client_ip
from app.models.enums import Roles
from app.schemas.assessments import StartAssessmentInput, SaveAnswerInput, SubmitAssessmentInput
from app.services.assessment_report_service import AssessmentReportService
from app.services.assessment_service import AssessmentService

router = APIRouter(prefix="/api/assessments", tags=["assessments"])

@router.post("/start", status_code=status.HTTP_200_OK)
async def start_assessment(
    request: Request,
    payload: StartAssessmentInput,
    current_user: dict = Depends(require_role([Roles.CANDIDATE]))
):
    ip = get_client_ip(request)
    return await AssessmentService.initialize_assessment(
        application_id=payload.applicationId,
        user_id=current_user["id"],
        ip=ip
    )

@router.get("/{assessmentId}/questions", status_code=status.HTTP_200_OK)
async def get_assessment_questions(
    assessmentId: int,
    current_user: dict = Depends(require_role([Roles.CANDIDATE]))
):
    questions = await AssessmentService.get_assessment_questions(
        assessment_id=assessmentId,
        user_id=current_user["id"]
    )
    return {"questions": questions}

@router.post("/save-answer", status_code=status.HTTP_200_OK)
async def save_answer(
    payload: SaveAnswerInput,
    current_user: dict = Depends(require_role([Roles.CANDIDATE]))
):
    await AssessmentService.save_assessment_answer(
        assessment_id=payload.assessmentId,
        question_id=payload.questionId,
        selected_option=payload.selectedOption,
        user_id=current_user["id"]
    )
    return {"success": True, "message": "Answer saved"}

@router.post("/submit", status_code=status.HTTP_200_OK)
async def submit_assessment(
    request: Request,
    payload: SubmitAssessmentInput,
    current_user: dict = Depends(require_role([Roles.CANDIDATE]))
):
    ip = get_client_ip(request)
    return await AssessmentService.submit_and_grade_assessment(
        assessment_id=payload.assessmentId,
        hr_user_id=current_user["id"],
        ip=ip,
        user_id=current_user["id"]
    )

@router.get("/candidate/tests", status_code=status.HTTP_200_OK)
async def get_candidate_tests(current_user: dict = Depends(require_role([Roles.CANDIDATE]))):
    tests = await AssessmentReportService.get_candidate_tests(user_id=current_user["id"])
    return {"tests": tests}

@router.get("/report/{applicationId}", status_code=status.HTTP_200_OK)
async def get_test_report(
    applicationId: int,
    current_user: dict = Depends(get_current_user)
):
    return await AssessmentReportService.get_test_report(
        application_id=applicationId,
        requesting_user_id=current_user["id"],
        requesting_user_role=current_user.get("role")
    )

@router.post("/report/{applicationId}/analysis", status_code=status.HTTP_200_OK)
async def retry_report_analysis(
    applicationId: int,
    current_user: dict = Depends(require_role([Roles.HR, Roles.ADMIN]))
):
    return await AssessmentReportService.retry_ai_report(application_id=applicationId)

@router.get("/admin/tests", status_code=status.HTTP_200_OK)
async def get_admin_tests(
    candidateName: Optional[str] = Query(None),
    jobTitle: Optional[str] = Query(None),
    testStatus: Optional[str] = Query(None),
    passFail: Optional[str] = Query(None),
    minScore: Optional[str] = Query(None),
    current_user: dict = Depends(require_role([Roles.HR, Roles.ADMIN]))
):
    filters = {
        "candidateName": candidateName,
        "jobTitle": jobTitle,
        "testStatus": testStatus,
        "passFail": passFail,
        "minScore": minScore
    }
    tests = await AssessmentReportService.get_admin_tests_list(filters=filters)
    return {"tests": tests}
