from fastapi.testclient import TestClient

from app.main import app


client = TestClient(app)


def test_health_endpoint():
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_unused_agent_api_is_removed():
    paths = client.get("/openapi.json").json()["paths"]
    assert not [path for path in paths if path.startswith("/api/agents")]


def test_openapi_documents_interviewer_approval_workflow():
    response = client.get("/openapi.json")
    assert response.status_code == 200
    paths = response.json()["paths"]
    assert "/api/interviews/{id}/approval" in paths
    assert "/api/interviews/{id}/alternative" in paths
    assert "/api/interviews/{id}/accept-alternative" in paths
    assert "/api/interviews/{id}/confirm" in paths
    assert "/api/interviews/{id}/cancel" in paths


def test_validation_error_has_project_error_contract():
    response = client.post("/api/auth/login", json={"email": "not-an-email", "password": ""})
    assert response.status_code == 400
    assert "error" in response.json()
