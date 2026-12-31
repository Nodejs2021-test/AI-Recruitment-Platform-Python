from app.core.concurrency import run_in_background
from app.repositories.audit_repository import audit_log_repository
from typing import Optional
import logging

logger = logging.getLogger("audit")

class AuditService:
    @staticmethod
    def log(user_id: Optional[int], action: str, ip_address: Optional[str] = None, details: Optional[str] = None):
        run_in_background(AuditService._write, user_id, action, ip_address, details)

    @staticmethod
    def _write(user_id: Optional[int], action: str, ip_address: Optional[str], details: Optional[str]):
        try:
            audit_log_repository.table().insert({
                "userId": user_id,
                "action": action,
                "ipAddress": ip_address,
                "details": details
            }).execute()
        except Exception as error:
            logger.error(f"Failed to write audit log: {error}")
