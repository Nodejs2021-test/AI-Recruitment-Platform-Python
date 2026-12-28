import asyncio

from app.services.ai.multi_agent import planning_node, reviewer_node, qa_node, route_after_qa


def test_planning_creates_supported_resume_plan():
    state = {
        "workflow_id": "test-workflow",
        "workflow": "resume_match",
        "application_id": 1,
        "job_id": 2,
        "candidate_id": 3,
        "context": {},
        "history": [],
        "status": "PENDING",
        "human_approval": "NOT_REQUIRED",
    }
    result = planning_node(state)
    assert result["status"] == "RUNNING"
    assert [step["agent"] for step in result["plan"]] == ["resume_intelligence", "matching"]


def test_planning_rejects_unknown_workflow():
    state = {
        "workflow_id": "test-workflow",
        "workflow": "unknown",
        "context": {},
        "history": [],
        "status": "PENDING",
    }
    result = planning_node(state)
    assert result["status"] == "FAILED"
    assert "Unsupported workflow" in result["error"]


def test_reviewer_and_qa_require_human_approval_for_decision():
    state = {
        "workflow_id": "test-workflow",
        "workflow": "candidate_decision",
        "context": {},
        "history": [],
        "status": "RUNNING",
        "execution_result": {"decision": "HUMAN_REVIEW_REQUIRED"},
        "human_approval": "NOT_REQUIRED",
    }
    reviewer_node(state)
    qa_node(state)
    assert state["status"] == "WAITING_FOR_HUMAN"
    assert route_after_qa(state) == "human"
