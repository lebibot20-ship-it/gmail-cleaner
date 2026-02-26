"""
Gmail Attachment Operations
---------------------------
Download attachments from emails and optionally upload to Google Drive.
"""

import base64
import io
import json
import logging
import os
import re
import time

from app.core import state
from app.services.auth import get_gmail_service

logger = logging.getLogger(__name__)


def save_attachments_background(
    message_ids: list[str],
    to_drive: bool = False,
    drive_folder_id: str = "root",
    local_dir: str = "",
) -> None:
    """
    Download attachments from specified emails.
    Optionally upload to Google Drive.

    Progress is tracked in state.attachment_status.
    """
    state.reset_attachments()

    if not message_ids:
        state.attachment_status["done"] = True
        state.attachment_status["error"] = "No messages specified"
        return

    service, error = get_gmail_service()
    if error:
        state.attachment_status["done"] = True
        state.attachment_status["error"] = error
        return

    # Local save directory
    if not local_dir:
        local_dir = os.path.expanduser("~/Downloads/gmail-attachments")
    os.makedirs(local_dir, exist_ok=True)

    total = len(message_ids)
    state.attachment_status["total"] = total
    state.attachment_status["message"] = f"Processing {total} emails..."

    saved_files = []
    errors = 0

    for idx, msg_id in enumerate(message_ids):
        try:
            # Get full message to access attachment data
            msg = service.users().messages().get(
                userId="me", id=msg_id, format="full"
            ).execute()

            attachments = _extract_attachments(service, msg_id, msg)

            for att in attachments:
                filename = _safe_filename(att["filename"])
                filepath = _unique_path(os.path.join(local_dir, filename))

                with open(filepath, "wb") as f:
                    f.write(att["data"])

                file_info = {
                    "filename": filename,
                    "path": filepath,
                    "size_bytes": len(att["data"]),
                    "content_type": att["content_type"],
                    "from_email": msg_id,
                }
                saved_files.append(file_info)

                logger.info(f"Saved: {filename} ({len(att['data'])} bytes)")

        except Exception as e:
            logger.warning(f"Error processing message {msg_id}: {e}")
            errors += 1

        # Update progress
        pct = int(((idx + 1) / total) * 100)
        state.attachment_status["progress"] = pct
        state.attachment_status["processed"] = idx + 1
        state.attachment_status["saved_count"] = len(saved_files)
        state.attachment_status["message"] = (
            f"Processed {idx + 1}/{total} emails, saved {len(saved_files)} files"
        )

        # Rate limiting
        if (idx + 1) % 10 == 0:
            time.sleep(0.3)

    # Optionally upload to Google Drive
    drive_result = None
    if to_drive and saved_files:
        state.attachment_status["message"] = "Uploading to Google Drive..."
        drive_result = _upload_to_drive(saved_files, drive_folder_id)

    state.attachment_status["done"] = True
    state.attachment_status["progress"] = 100
    state.attachment_status["saved_files"] = saved_files
    state.attachment_status["drive_result"] = drive_result
    state.attachment_status["errors"] = errors
    state.attachment_status["message"] = (
        f"Done! Saved {len(saved_files)} attachments ({errors} errors)"
    )


def _extract_attachments(service, msg_id: str, msg: dict) -> list[dict]:
    """Extract attachment data from a Gmail message."""
    attachments = []
    payload = msg.get("payload", {})

    for part in _walk_parts(payload):
        content_disp = str(part.get("Content-Disposition", ""))
        filename = part.get("filename", "")

        # Skip parts without filenames (inline content)
        if not filename:
            continue

        body = part.get("body", {})
        att_id = body.get("attachmentId")
        data = body.get("data")

        if att_id:
            # Attachment stored separately — fetch it
            try:
                att_response = service.users().messages().attachments().get(
                    userId="me", messageId=msg_id, id=att_id
                ).execute()
                data = att_response.get("data", "")
            except Exception as e:
                logger.warning(f"Failed to fetch attachment {att_id}: {e}")
                continue

        if data:
            attachments.append({
                "filename": filename,
                "content_type": part.get("mimeType", "application/octet-stream"),
                "data": base64.urlsafe_b64decode(data),
            })

    return attachments


def _walk_parts(payload: dict):
    """Recursively walk message parts to find attachments."""
    parts = payload.get("parts", [])
    for part in parts:
        yield part
        # Recurse into nested multipart
        if part.get("parts"):
            yield from _walk_parts(part)


def _upload_to_drive(files: list[dict], folder_id: str = "root") -> dict:
    """Upload saved files to Google Drive."""
    try:
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow
        from googleapiclient.discovery import build as build_service
        from googleapiclient.http import MediaFileUpload

        from app.core import settings
    except ImportError:
        return {"error": "Google API client not installed"}

    # Try to get Drive credentials (reuse Gmail token)
    token_file = settings.token_file
    if not os.path.exists(token_file):
        return {"error": "Not authenticated — sign in first"}

    try:
        creds = Credentials.from_authorized_user_file(token_file)
        # Note: Gmail scopes don't include Drive. If the user has also authorized
        # Drive scopes, this will work. Otherwise, we save locally only.
        drive = build_service("drive", "v3", credentials=creds)

        # Create a subfolder
        folder_meta = {
            "name": f"Gmail Attachments {time.strftime('%Y-%m-%d')}",
            "mimeType": "application/vnd.google-apps.folder",
            "parents": [folder_id],
        }
        folder = drive.files().create(body=folder_meta, fields="id,webViewLink").execute()
        drive_folder_id = folder["id"]
        drive_folder_url = folder.get("webViewLink", "")

        uploaded = 0
        errors = 0

        for file_info in files:
            filepath = file_info["path"]
            if not os.path.isfile(filepath):
                continue

            try:
                media = MediaFileUpload(filepath, mimetype=file_info.get("content_type"))
                file_meta = {
                    "name": file_info["filename"],
                    "parents": [drive_folder_id],
                }
                drive.files().create(body=file_meta, media_body=media, fields="id").execute()
                uploaded += 1
            except Exception as e:
                logger.warning(f"Drive upload failed for {file_info['filename']}: {e}")
                errors += 1

        return {
            "uploaded": uploaded,
            "errors": errors,
            "folder_id": drive_folder_id,
            "folder_url": drive_folder_url,
        }

    except Exception as e:
        logger.warning(f"Google Drive upload failed: {e}")
        return {"error": str(e), "hint": "Drive API may not be authorized. Files saved locally."}


def _safe_filename(filename: str) -> str:
    """Sanitize filename."""
    safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", filename)
    return safe[:200]


def _unique_path(filepath: str) -> str:
    """Add counter suffix if file already exists."""
    if not os.path.exists(filepath):
        return filepath
    base, ext = os.path.splitext(filepath)
    counter = 1
    while os.path.exists(f"{base}_{counter}{ext}"):
        counter += 1
    return f"{base}_{counter}{ext}"


def get_attachment_status() -> dict:
    """Get attachment download status (without file data)."""
    return {
        "progress": state.attachment_status.get("progress", 0),
        "processed": state.attachment_status.get("processed", 0),
        "total": state.attachment_status.get("total", 0),
        "saved_count": state.attachment_status.get("saved_count", 0),
        "message": state.attachment_status.get("message", ""),
        "done": state.attachment_status.get("done", False),
        "error": state.attachment_status.get("error"),
        "errors": state.attachment_status.get("errors", 0),
        "drive_result": state.attachment_status.get("drive_result"),
    }
