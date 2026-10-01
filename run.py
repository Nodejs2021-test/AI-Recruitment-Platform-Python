import uvicorn
from app.core.config import settings

if __name__ == "__main__":
    print(f"==================================================")
    print(f"🚀 AI Recruitment Python Server running on port {settings.PORT}")
    print(f"👉 Health check: http://localhost:{settings.PORT}/health")
    print(f"👉 Interactive Docs: http://localhost:{settings.PORT}/docs")
    print(f"==================================================")
    uvicorn.run("app.main:app", host="0.0.0.0", port=settings.PORT, reload=True)
