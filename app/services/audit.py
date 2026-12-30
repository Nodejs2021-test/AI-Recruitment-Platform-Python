from app.core.concurrency import run_in_background
from app.core.supabase import supabase_admin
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
            supabase_admin.table("audit_logs").insert({
                "userId": user_id,
                "action": action,
                "ipAddress": ip_address,
                "details": details
            }).execute()
        except Exception as error:
            logger.error(f"Failed to write audit log: {error}")
