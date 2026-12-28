import asyncio
import logging
import uuid
from datetime import datetime, timezone
from typing import Annotated, Any, Dict, Literal, TypedDict

from fastapi import HTTPException

from app.core.constants import Roles
from app.core.supabase import supabase_admin
from app.services.ai import AIService

logger = logging.getLogger("multi_agent")


class WorkflowState(TypedDict, total=False):
    workflow_id: str
    workflow: str
    application_id: int | None
    job_id: int | None
    candidate_id: int | None
    context: Dict[str, Any]
    user: Dict[str, Any]
    plan: list[Dict[str, Any]]
    step_index: int
    execution_result: Dict[str, Any]
    review_result: Dict[str, Any]
    qa_result: Dict[str, Any]
    history: list[Dict[str, Any]]
    retry_count: int
    status: str
    human_approval: str
    human_notes: str
    error: str | None


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _record(state: WorkflowState, agent: str, action: str, result: Dict[str, Any] | None = None) -> None:
    state.setdefault("history", []).append({
        "agent": agent,
        "action": action,
        "result": result or {},
        "timestamp": _utc_now(),
    })


def _persist_workflow(state: WorkflowState) -> None:
    payload = {
        "workflowId": state["workflow_id"],
        "workflow": state["workflow"],
        "applicationId": state.get("application_id"),
        "jobId": state.get("job_id"),
        "candidateId": state.get("candidate_id"),
        "status": state["status"],
        "humanApproval": state.get("human_approval", "NOT_REQUIRED"),
        "humanNotes": state.get("human_notes", ""),
        "state": dict(state),
        "history": state.get("history", []),
        "error": state.get("error"),
        "updatedAt": _utc_now(),
    }
    try:
        existing = supabase_admin.table("agent_workflow_runs").select("id").eq(
            "workflowId", state["workflow_id"]
        ).maybe_single().execute()
        if existing.data:
            supabase_admin.table("agent_workflow_runs").update(payload).eq(
                "workflowId", state["workflow_id"]
            ).execute()
        else:
            payload["createdAt"] = _utc_now()
            supabase_admin.table("agent_workflow_runs").insert(payload).execute()
    except Exception as exc:
        logger.error("Failed to persist workflow state: %s", exc)


def planning_node(state: WorkflowState) -> WorkflowState:
    workflow = state["workflow"].lower().strip()
    plan_by_workflow = {
        "resume_parse": ["resume_intelligence"],
        "job_parse": ["job_description"],
        "resume_match": ["resume_intelligence", "matching"],
        "resume_optimize": ["resume_intelligence", "resume_optimizer"],
        "assessment": ["assessment"],
        "interview": ["interview"],
        "candidate_decision": ["matching", "human_decision_support"],
    }
    agents = plan_by_workflow.get(workflow)
    if not agents:
        state["error"] = f"Unsupported workflow: {state['workflow']}"
        state["status"] = "FAILED"
        _record(state, "planning", "reject_unsupported_workflow", {"workflow": state["workflow"]})
        _persist_workflow(state)
        return state

    state["plan"] = [{"agent": agent, "status": "PENDING"} for agent in agents]
    state["step_index"] = 0
    state["retry_count"] = 0
    state["status"] = "RUNNING"
    _record(state, "planning", "create_execution_plan", {"steps": agents})
    _persist_workflow(state)
    return state


async def execution_node(state: WorkflowState) -> WorkflowState:
    if state.get("error") or state["status"] == "FAILED":
        return state

    plan = state.get("plan", [])
    index = state.get("step_index", 0)
    if index >= len(plan):
        state["status"] = "EXECUTION_COMPLETE"
        _record(state, "execution", "all_steps_complete")
        _persist_workflow(state)
        return state

    agent_name = plan[index]["agent"]
    context = state.get("context", {})

    try:
        if agent_name == "resume_intelligence":
            result = await AIService.parse_resume(
                context["resume_path"], context.get("resume_name", "resume.pdf")
            )
        elif agent_name == "job_description":
            result = await AIService.generate_job_from_jd(context["job_description_path"])
        elif agent_name == "matching":
            result = await AIService.analyze_resume(
                context["resume_path"],
                context.get("job", {}),
            )
        elif agent_name == "resume_optimizer":
            result = await AIService.generate_optimized_resume(
                context.get("job_description", ""),
                context.get("resume_text", ""),
            )
        elif agent_name == "assessment":
            result = await AIService.generate_questions(
                skills_with_ratings=context.get("skills", []),
                previous_questions=context.get("previous_questions", []),
                experience_years=context.get("experience_years"),
                job=context.get("job"),
            )
        elif agent_name == "interview":
            result = await AIService.generate_video_interview_questions(
                job_title=context.get("job_title", "Position"),
                job_description=context.get("job_description", ""),
                cv_text=context.get("resume_text", ""),
                skills_with_ratings=context.get("skills", []),
                round1_score=float(context.get("round1_score", 0)),
            )
        elif agent_name == "human_decision_support":
            result = {
                "decision": "HUMAN_REVIEW_REQUIRED",
                "summary": context.get("summary", ""),
                "evidence": context.get("evidence", {}),
            }
        else:
            result = {"status": "NOT_IMPLEMENTED", "agent": agent_name}

        plan[index]["status"] = "COMPLETE"
        state["execution_result"] = result
        state["step_index"] = index + 1
        _record(state, "execution", f"execute_{agent_name}", result)
    except Exception as exc:
        logger.exception("Execution agent failed for %s", agent_name)
        state["error"] = str(exc)
        state["retry_count"] = state.get("retry_count", 0) + 1
        plan[index]["status"] = "FAILED"
        _record(state, "execution", f"failed_{agent_name}", {"error": str(exc)})
        if state["retry_count"] <= 2:
            state["status"] = "RETRY"
        else:
            state["status"] = "FAILED"

    _persist_workflow(state)
    return state


def reviewer_node(state: WorkflowState) -> WorkflowState:
    result = state.get("execution_result")
    if state.get("status") in ("FAILED", "RETRY"):
        return state
    if not isinstance(result, dict) or not result:
        state["review_result"] = {"passed": False, "issues": ["Execution result is missing"]}
        state["status"] = "NEEDS_CORRECTION"
    else:
        state["review_result"] = {"passed": True, "issues": []}
    _record(state, "reviewer", "review_execution_result", state["review_result"])
    _persist_workflow(state)
    return state


def qa_node(state: WorkflowState) -> WorkflowState:
    if state.get("status") in ("FAILED", "RETRY", "NEEDS_CORRECTION"):
        return state

    review = state.get("review_result", {})
    workflow = state["workflow"].lower()
    requires_human = workflow in ("candidate_decision",)
    if not review.get("passed"):
        qa_result = {"passed": False, "issues": review.get("issues", [])}
        state["status"] = "FAILED"
    elif requires_human and state.get("human_approval", "NOT_REQUIRED") == "NOT_REQUIRED":
        qa_result = {"passed": True, "issues": [], "humanApprovalRequired": True}
        state["status"] = "WAITING_FOR_HUMAN"
        state["human_approval"] = "PENDING"
    else:
        qa_result = {"passed": True, "issues": [], "humanApprovalRequired": False}
        state["status"] = "COMPLETED"

    state["qa_result"] = qa_result
    _record(state, "quality_assurance", "validate_result", qa_result)
    _persist_workflow(state)
    return state


def human_node(state: WorkflowState) -> WorkflowState:
    if state.get("status") != "WAITING_FOR_HUMAN":
        return state
    _record(state, "human", "await_decision", {"workflowId": state["workflow_id"]})
    _persist_workflow(state)
    return state


def route_after_planning(state: WorkflowState) -> Literal["execution", "failed"]:
    return "failed" if state.get("status") == "FAILED" else "execution"


def route_after_execution(state: WorkflowState) -> Literal["execution", "review", "failed"]:
    if state.get("status") == "FAILED":
        return "failed"
    if state.get("status") == "RETRY":
        return "execution"
    if state.get("step_index", 0) < len(state.get("plan", [])):
        return "execution"
    return "review"


def route_after_review(state: WorkflowState) -> Literal["qa", "planning", "failed"]:
    review = state.get("review_result", {})
    if not review.get("passed"):
        return "planning"
    return "qa"


def route_after_qa(state: WorkflowState) -> Literal["human", "completed"]:
    return "human" if state.get("status") == "WAITING_FOR_HUMAN" else "completed"


def _build_graph():
    try:
        from langgraph.graph import StateGraph, END
    except ImportError as exc:
        raise RuntimeError(
            "LangGraph is not installed. Install backend requirements before starting agents."
        ) from exc

    graph = StateGraph(WorkflowState)
    graph.add_node("planning", planning_node)
    graph.add_node("execution", execution_node)
    graph.add_node("reviewer", reviewer_node)
    graph.add_node("quality_assurance", qa_node)
    graph.add_node("human", human_node)
    graph.add_edge("planning", "execution")
    graph.add_edge("execution", "execution")
    graph.add_conditional_edges("execution", route_after_execution, {
        "execution": "execution",
        "review": "reviewer",
        "failed": END,
    })
    graph.add_conditional_edges("reviewer", route_after_review, {
        "qa": "quality_assurance",
        "planning": "planning",
        "failed": END,
    })
    graph.add_conditional_edges("quality_assurance", route_after_qa, {
        "human": "human",
        "completed": END,
    })
    graph.add_edge("human", END)
    graph.set_entry_point("planning")
    return graph.compile()


async def run_recruitment_workflow(
    workflow: str,
    application_id: int | None,
    job_id: int | None,
    candidate_id: int | None,
    context: Dict[str, Any],
    user: Dict[str, Any],
) -> Dict[str, Any]:
    state: WorkflowState = {
        "workflow_id": str(uuid.uuid4()),
        "workflow": workflow,
        "application_id": application_id,
        "job_id": job_id,
        "candidate_id": candidate_id,
        "context": context,
        "user": user,
        "history": [],
        "retry_count": 0,
        "status": "PENDING",
        "human_approval": "NOT_REQUIRED",
        "error": None,
    }
    try:
        graph = _build_graph()
        final_state = await graph.ainvoke(state)
        _persist_workflow(final_state)
        return {
            "workflowId": final_state["workflow_id"],
            "status": final_state["status"],
            "humanApproval": final_state.get("human_approval", "NOT_REQUIRED"),
            "result": final_state.get("execution_result"),
            "review": final_state.get("review_result"),
            "quality": final_state.get("qa_result"),
            "history": final_state.get("history", []),
            "error": final_state.get("error"),
        }
    except Exception as exc:
        logger.exception("Workflow orchestration failed")
        state["status"] = "FAILED"
        state["error"] = str(exc)
        _record(state, "system", "workflow_failure", {"error": str(exc)})
        _persist_workflow(state)
        raise HTTPException(status_code=500, detail=f"Workflow could not be executed: {exc}")


async def approve_recruitment_workflow(
    workflow_id: str,
    approved: bool,
    notes: str,
    user: Dict[str, Any],
) -> Dict[str, Any]:
    if user.get("role") not in (Roles.HR, Roles.ADMIN):
        raise HTTPException(status_code=403, detail="Human workflow approval is restricted to HR and administrators")

    try:
        result = supabase_admin.table("agent_workflow_runs").select("*").eq(
            "workflowId", workflow_id
        ).maybe_single().execute()
    except Exception as exc:
        raise HTTPException(status_code=500, detail="Unable to access workflow state") from exc

    if not result.data:
        raise HTTPException(status_code=404, detail="Workflow run not found")

    row = result.data
    if row.get("status") != "WAITING_FOR_HUMAN":
        raise HTTPException(status_code=409, detail="Workflow is not awaiting human approval")

    state = row.get("state") or {}
    state["human_approval"] = "APPROVED" if approved else "REJECTED"
    state["human_notes"] = notes
    state["status"] = "COMPLETED" if approved else "REJECTED"
    _record(state, "human", "approval_decision", {
        "approved": approved,
        "notes": notes,
        "reviewedBy": user.get("email"),
    })
    _persist_workflow(state)

    return {
        "workflowId": workflow_id,
        "status": state["status"],
        "humanApproval": state["human_approval"],
        "notes": notes,
        "history": state.get("history", []),
    }
