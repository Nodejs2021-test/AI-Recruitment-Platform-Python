import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
import re
import logging
from app.core.config import settings
from app.core.supabase import supabase_admin

logger = logging.getLogger("email")

class EmailService:
    @staticmethod
    def _send_mail(to: str, subject: str, html: str) -> bool:
        from_email = settings.SMTP_FROM or "no-reply@recruitmentplatform.local"
        host = settings.SMTP_HOST
        port = settings.SMTP_PORT
        user = settings.SMTP_USER
        password = settings.SMTP_PASS

        # Strip HTML for console logging
        plain_text = re.sub(r'<[^>]*>', '', html)

        if not user or not password:
            logger.info("\n--- [MOCK EMAIL SENT] ---")
            logger.info(f"From: {from_email}\nTo: {to}\nSubject: {subject}\nContent:\n{plain_text}")
            logger.info("-------------------------\n")
            try:
                supabase_admin.table("email_logs").insert({
                    "recipient": to,
                    "subject": subject,
                    "body": html,
                    "status": "SENT_MOCK"
                }).execute()
            except Exception as e:
                logger.error(f"Failed to record email log: {e}")
            return True

        try:
            msg = MIMEMultipart("alternative")
            msg["Subject"] = subject
            msg["From"] = from_email
            msg["To"] = to

            part = MIMEText(html, "html")
            msg.attach(part)

            server = smtplib.SMTP(host, port, timeout=3)
            if port == 465:
                server = smtplib.SMTP_SSL(host, port, timeout=3)
            elif port == 587:
                server.starttls()

            if user and password:
                server.login(user, password)

            server.sendmail(from_email, [to], msg.as_string())
            server.quit()

            logger.info(f"[EMAIL SENT] To: {to}, Subject: {subject}")
            supabase_admin.table("email_logs").insert({
                "recipient": to,
                "subject": subject,
                "body": html,
                "status": "SENT"
            }).execute()
            return True
        except Exception as err:
            logger.warning(f"SMTP failed, falling back to mock mode. Error: {err}")
            logger.info("\n--- [FALLBACK MOCK EMAIL SENT] ---")
            logger.info(f"From: {from_email}\nTo: {to}\nSubject: {subject}\nContent:\n{plain_text}")
            logger.info("----------------------------------\n")
            try:
                supabase_admin.table("email_logs").insert({
                    "recipient": to,
                    "subject": subject,
                    "body": html,
                    "status": "SENT_MOCK"
                }).execute()
            except Exception as e:
                logger.error(f"Failed to record email log: {e}")
            return True

    @staticmethod
    def send_registration_email(full_name: str, recipient_email: str) -> bool:
        subject = "Welcome to AI Recruitment Platform!"
        html = f"""
        <div style="font-family: sans-serif; max-width: 600px; margin: 0 auto; padding: 20px; border: 1px solid #eee; border-radius: 8px;">
          <h2 style="color: #4f46e5;">Welcome, {full_name}!</h2>
          <p>Thank you for registering on our AI-Powered Recruitment Platform. Your account has been successfully created.</p>
          <p>You can now browse open positions, apply with one click, and track your assessment and interview progress.</p>
          <div style="margin: 24px 0;">
            <a href="{settings.FRONTEND_URL}/login" style="background-color: #4f46e5; color: white; padding: 12px 24px; text-decoration: none; border-radius: 4px; font-weight: bold; display: inline-block;">Log in to Your Dashboard</a>
          </div>
          <p>Best regards,<br/>Recruitment Team</p>
        </div>
        """
        return EmailService._send_mail(recipient_email, subject, html)

    @staticmethod
    def send_test_invitation_email(candidate_name: str, recipient_email: str, job_title: str, test_link: str) -> bool:
        subject = f"Next Steps: AI Technical Assessment for {job_title}"
        html = f"""
        <div style="font-family: sans-serif; max-width: 600px; margin: 0 auto; padding: 20px; border: 1px solid #eee; border-radius: 8px;">
          <h2 style="color: #4f46e5;">Hello {candidate_name},</h2>
          <p>Thank you for applying for the <strong>{job_title}</strong> role!</p>
          <p>Your resume has been successfully analyzed. The next step is a 15-minute adaptive technical assessment designed to evaluate your skills.</p>
          <div style="margin: 24px 0;">
            <a href="{test_link}" style="background-color: #4f46e5; color: white; padding: 12px 24px; text-decoration: none; border-radius: 4px; font-weight: bold; display: inline-block;">Start Assessment</a>
          </div>
          <p>Best regards,<br/>Recruitment Team</p>
        </div>
        """
        return EmailService._send_mail(recipient_email, subject, html)

    @staticmethod
    def send_shortlist_email(candidate_name: str, recipient_email: str, availability_link: str) -> bool:
        subject = "Congratulations! You Have Been Shortlisted"
        html = f"""
        <div style="font-family: sans-serif; max-width: 600px; margin: 0 auto; padding: 20px; border: 1px solid #eee; border-radius: 8px;">
          <h2 style="color: #4f46e5;">Congratulations, {candidate_name}!</h2>
          <p>We have reviewed your application and test results, and we are pleased to inform you that you have been shortlisted for the next round.</p>
          <p><strong>Next Steps:</strong> Please submit your interview availability using the link below:</p>
          <div style="margin: 24px 0;">
            <a href="{availability_link}" style="background-color: #4f46e5; color: white; padding: 12px 24px; text-decoration: none; border-radius: 4px; font-weight: bold; display: inline-block;">Submit Availability</a>
          </div>
          <p>Best regards,<br/>Recruitment Team</p>
        </div>
        """
        return EmailService._send_mail(recipient_email, subject, html)

    @staticmethod
    def send_rejection_email(candidate_name: str, recipient_email: str, job_title: str) -> bool:
        subject = "Application Status Update"
        html = f"""
        <div style="font-family: sans-serif; max-width: 600px; margin: 0 auto; padding: 20px; border: 1px solid #eee; border-radius: 8px;">
          <h2>Application Update - {job_title}</h2>
          <p>Dear {candidate_name},</p>
          <p>Thank you for your interest in the {job_title} position and for taking the time to complete our assessments.</p>
          <p>After careful consideration, we regret to inform you that we will not be moving forward with your application at this time.</p>
          <p>We will keep your profile in our database for future opportunities matching your skillset.</p>
          <p>Best regards,<br/>Recruitment Team</p>
        </div>
        """
        return EmailService._send_mail(recipient_email, subject, html)

    @staticmethod
    def send_selection_email(candidate_name: str, recipient_email: str, job_title: str) -> bool:
        subject = f"Job Offer / Selection Update: {job_title}"
        html = f"""
        <div style="font-family: sans-serif; max-width: 600px; margin: 0 auto; padding: 20px; border: 1px solid #eee; border-radius: 8px;">
          <h2 style="color: #16a34a;">Congratulations, {candidate_name}!</h2>
          <p>We are delighted to inform you that following your evaluations and interviews, you have been <strong>SELECTED</strong> for the <strong>{job_title}</strong> role!</p>
          <p>Our HR department will reach out shortly with formal offer documents and next steps.</p>
          <p>Warmest regards,<br/>Recruitment Team</p>
        </div>
        """
        return EmailService._send_mail(recipient_email, subject, html)

    @staticmethod
    def send_interview_scheduled_email(candidate_name: str, recipient_email: str, job_title: str, date: str, time_slot: str, interviewer: str, meeting_link: str, time_zone: str = "") -> bool:
        subject = "Interview Scheduled - Congratulations!"
        time_zone_label = f" ({time_zone})" if time_zone else ""
        html = f"""
        <div style="font-family: sans-serif; max-width: 600px; margin: 0 auto; padding: 20px; border: 1px solid #eee; border-radius: 8px;">
          <h2 style="color: #4f46e5;">Interview Scheduled</h2>
          <p>Dear {candidate_name},</p>
          <p>Your interview for the <strong>{job_title}</strong> position has been scheduled:</p>
          <table style="width: 100%; margin: 20px 0; border-collapse: collapse;">
            <tr><td style="padding: 8px 0; font-weight: bold; width: 120px;">Date:</td><td>{date}</td></tr>
            <tr><td style="padding: 8px 0; font-weight: bold;">Time Slot:</td><td>{time_slot}{time_zone_label}</td></tr>
            <tr><td style="padding: 8px 0; font-weight: bold;">Interviewer:</td><td>{interviewer}</td></tr>
            <tr><td style="padding: 8px 0; font-weight: bold;">Meeting Link:</td><td><a href="{meeting_link}" style="color: #4f46e5;">Join Meeting</a></td></tr>
          </table>
          <p>Best regards,<br/>Recruitment Team</p>
        </div>
        """
        return EmailService._send_mail(recipient_email, subject, html)

    @staticmethod
    def send_interview_approval_request_email(
        interviewer_email: str,
        interviewer_name: str,
        candidate_name: str,
        job_title: str,
        date: str,
        time_slot: str,
        time_zone: str,
        meeting_link: str,
        frontend_url: str,
        availability_note: str = "",
    ) -> bool:
        is_alternative_request = bool(availability_note)
        subject_prefix = "Alternative time requested" if is_alternative_request else "Interview approval requested"
        subject = f"{subject_prefix}: {candidate_name} - {job_title}"
        dashboard_link = f"{frontend_url.rstrip('/')}/hr-dashboard"
        html = f"""
        <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto; padding: 24px; border: 1px solid #e2e8f0; border-radius: 8px;">
          <h2 style="color: #0f172a;">{subject_prefix}</h2>
          <p>Hello {interviewer_name},</p>
          <p>{availability_note or "Please review this interview request in your HR workspace."}</p>
          <table style="width: 100%; margin: 20px 0; border-collapse: collapse;">
            <tr><td style="padding: 8px 0; font-weight: bold; width: 140px;">Candidate:</td><td>{candidate_name}</td></tr>
            <tr><td style="padding: 8px 0; font-weight: bold;">Position:</td><td>{job_title}</td></tr>
            <tr><td style="padding: 8px 0; font-weight: bold;">Date:</td><td>{date}</td></tr>
            <tr><td style="padding: 8px 0; font-weight: bold;">Time:</td><td>{time_slot} ({time_zone})</td></tr>
          </table>
          <p><a href="{meeting_link}">Meeting details</a></p>
          <p><a href="{dashboard_link}" style="display:inline-block;padding:10px 16px;background:#1d4ed8;color:#fff;text-decoration:none;border-radius:6px;">Review request</a></p>
          <p style="color:#64748b;font-size:12px;">Sign in with this email address to review the request or suggest another candidate-submitted time.</p>
        </div>
        """
        return EmailService._send_mail(interviewer_email, subject, html)

    @staticmethod
    def send_interview_request_update_email(
        recipient_email: str,
        candidate_name: str,
        status: str,
        notes: str,
        frontend_url: str,
    ) -> bool:
        subject = f"Interview request {status.lower().replace('_', ' ')}: {candidate_name}"
        dashboard_link = f"{frontend_url.rstrip('/')}/hr-dashboard"
        detail = f"<p>Interviewer notes: {notes}</p>" if notes else ""
        html = f"""
        <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto; padding: 24px; border: 1px solid #e2e8f0; border-radius: 8px;">
          <h2 style="color: #0f172a;">Interview request update</h2>
          <p>The request for <strong>{candidate_name}</strong> is now <strong>{status.replace('_', ' ').title()}</strong>.</p>
          {detail}
          <p><a href="{dashboard_link}">Open the recruiting workspace</a></p>
        </div>
        """
        return EmailService._send_mail(recipient_email, subject, html)

    @staticmethod
    def send_interview_cancellation_email(recipient_email: str, candidate_name: str, job_title: str, date: str, time_slot: str) -> bool:
        subject = f"Interview cancelled: {candidate_name} - {job_title}"
        html = f"""
        <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto; padding: 24px; border: 1px solid #e2e8f0; border-radius: 8px;">
          <h2 style="color: #0f172a;">Interview cancelled</h2>
          <p>The interview for <strong>{candidate_name}</strong> for <strong>{job_title}</strong> has been cancelled.</p>
          <p>{date} · {time_slot}</p>
          <p>Please contact the recruiting team if you have questions.</p>
        </div>
        """
        return EmailService._send_mail(recipient_email, subject, html)

    @staticmethod
    def send_hr_interview_notification_email(hr_email: str, candidate_name: str, job_title: str, date: str, time_slot: str, interviewer: str, meeting_link: str) -> bool:
        subject = f"Interview Confirmed: {candidate_name} - {job_title}"
        html = f"""
        <div style="font-family: sans-serif; max-width: 600px; margin: 0 auto; padding: 20px; border: 1px solid #eee; border-radius: 8px;">
          <h2 style="color: #4f46e5;">Interview Booking Confirmed</h2>
          <p>You have successfully scheduled an interview with <strong>{candidate_name}</strong> for the <strong>{job_title}</strong> position.</p>
          <table style="width: 100%; margin: 20px 0; border-collapse: collapse;">
            <tr><td style="padding: 8px 0; font-weight: bold; width: 120px;">Date:</td><td>{date}</td></tr>
            <tr><td style="padding: 8px 0; font-weight: bold;">Time Slot:</td><td>{time_slot}</td></tr>
            <tr><td style="padding: 8px 0; font-weight: bold;">Interviewer:</td><td>{interviewer}</td></tr>
            <tr><td style="padding: 8px 0; font-weight: bold;">Meeting Link:</td><td><a href="{meeting_link}" style="color: #4f46e5;">Join Meeting</a></td></tr>
          </table>
        </div>
        """
        return EmailService._send_mail(hr_email, subject, html)

    @staticmethod
    def send_assessment_completed_email(hr_email: str, candidate_name: str, job_title: str, score: float, recommendation: str) -> bool:
        subject = f"Assessment Completed: {candidate_name} - {job_title}"
        score_color = "#10b981" if score >= 70 else "#ef4444"
        html = f"""
        <div style="font-family: sans-serif; max-width: 600px; margin: 0 auto; padding: 20px; border: 1px solid #eee; border-radius: 8px;">
          <h2 style="color: #4f46e5;">Candidate Assessment Completed</h2>
          <p><strong>{candidate_name}</strong> has just completed the AI Assessment for <strong>{job_title}</strong>.</p>
          <table style="width: 100%; margin: 20px 0; border-collapse: collapse;">
            <tr><td style="padding: 8px 0; font-weight: bold; width: 150px;">Final Score:</td><td style="color: {score_color}; font-size: 18px;"><strong>{score}%</strong></td></tr>
            <tr><td style="padding: 8px 0; font-weight: bold;">Recommendation:</td><td><strong>{recommendation}</strong></td></tr>
          </table>
          <p>Please log in to the HR Dashboard to review the detailed AI Evaluation Report.</p>
        </div>
        """
        return EmailService._send_mail(hr_email, subject, html)

    @staticmethod
    def send_password_reset_email(recipient_email: str, reset_link: str) -> bool:
        subject = "Reset Your Password - AI Recruitment Platform"
        html = f"""
        <div style="font-family: sans-serif; max-width: 600px; margin: 0 auto; padding: 20px; border: 1px solid #eee; border-radius: 8px;">
          <h2 style="color: #4f46e5;">Password Reset Request</h2>
          <p>You requested to reset your password. Click the link below to set a new password:</p>
          <div style="margin: 24px 0;">
            <a href="{reset_link}" style="background-color: #4f46e5; color: white; padding: 12px 24px; text-decoration: none; border-radius: 4px; font-weight: bold; display: inline-block;">Reset Password</a>
          </div>
          <p>If you did not request this, please ignore this email.</p>
        </div>
        """
        return EmailService._send_mail(recipient_email, subject, html)

    @staticmethod
    def send_interview_reminder_email(candidate_name: str, recipient_email: str, job_title: str, date: str, time_slot: str, interview_mode: str, meeting_link_or_venue: str, additional_instructions: str = "", custom_message: str = "", time_zone: str = "") -> bool:
        subject = f"Interview Reminder - {job_title}"
        venue_label = "Meeting Link" if interview_mode == "Online" else "Venue Location"
        time_zone_label = f" ({time_zone})" if time_zone else ""
        instructions_section = f"<p><strong>Instructions:</strong> {additional_instructions}</p>" if additional_instructions else ""
        custom_msg_section = f"<p style='background: #f3f4f6; padding: 12px; border-radius: 4px;'>{custom_message}</p>" if custom_message else ""

        html = f"""
        <div style="font-family: sans-serif; max-width: 600px; margin: 0 auto; padding: 20px; border: 1px solid #eee; border-radius: 8px;">
          <h2 style="color: #4f46e5;">Interview Reminder</h2>
          <p>Dear {candidate_name},</p>
          <p>This is a reminder for your upcoming interview for the <strong>{job_title}</strong> role.</p>
          {custom_msg_section}
          <table style="width: 100%; margin: 20px 0; border-collapse: collapse;">
            <tr><td style="padding: 8px 0; font-weight: bold; width: 120px;">Date:</td><td>{date}</td></tr>
            <tr><td style="padding: 8px 0; font-weight: bold;">Time Slot:</td><td>{time_slot}{time_zone_label}</td></tr>
            <tr><td style="padding: 8px 0; font-weight: bold;">Mode:</td><td>{interview_mode}</td></tr>
            <tr><td style="padding: 8px 0; font-weight: bold;">{venue_label}:</td><td>{meeting_link_or_venue}</td></tr>
          </table>
          {instructions_section}
          <p>Best regards,<br/>Recruitment Team</p>
        </div>
        """
        return EmailService._send_mail(recipient_email, subject, html)
