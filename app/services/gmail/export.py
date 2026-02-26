"""
Gmail Export Operations
-----------------------
Full metadata export for all emails: sender, date, subject, size, attachments, labels.
Produces a JSON dump for offline analysis and cleanup planning.
"""

import json
import logging
import time
from email.utils import parsedate_to_datetime

from app.core import state
from app.services.auth import get_gmail_service
from app.services.gmail.helpers import get_sender_info, get_subject

logger = logging.getLogger(__name__)


def export_metadata_background(limit: int = 0, query: str = "") -> None:
    """
    Export metadata for ALL emails (or up to `limit`).
    Stores result in state.export_status for polling.

    Each email record contains:
      - id, threadId, subject, from_name, from_email, date, date_raw
      - labels, size_bytes, snippet
      - has_attachment, attachment_names (from headers)
      - has_unsubscribe, unsubscribe_url
    """
    state.reset_export()

    service, error = get_gmail_service()
    if error:
        state.export_status["done"] = True
        state.export_status["error"] = error
        return

    state.export_status["message"] = "Fetching email list..."

    try:
        # Phase 1: Collect all message IDs
        message_ids = []
        page_token = None
        max_per_page = 500

        while True:
            list_params = {"userId": "me", "maxResults": max_per_page}
            if page_token:
                list_params["pageToken"] = page_token
            if query:
                list_params["q"] = query

            result = service.users().messages().list(**list_params).execute()
            messages = result.get("messages", [])
            message_ids.extend([m["id"] for m in messages])

            state.export_status["message"] = f"Found {len(message_ids):,} emails..."

            page_token = result.get("nextPageToken")
            if not page_token:
                break
            if limit > 0 and len(message_ids) >= limit:
                message_ids = message_ids[:limit]
                break

        total = len(message_ids)
        if total == 0:
            state.export_status["done"] = True
            state.export_status["message"] = "No emails found"
            return

        state.export_status["total"] = total
        state.export_status["message"] = f"Downloading metadata for {total:,} emails..."

        # Phase 2: Fetch metadata in batches (100 per batch request)
        all_metadata = []
        batch_size = 100
        processed = 0

        for i in range(0, total, batch_size):
            batch_ids = message_ids[i : i + batch_size]
            batch_results = []

            def callback(_request_id, response, exception, results=batch_results):
                if exception:
                    logger.debug(f"Batch fetch error: {exception}")
                    return
                if response:
                    results.append(response)

            batch = service.new_batch_http_request(callback=callback)
            for msg_id in batch_ids:
                batch.add(
                    service.users().messages().get(
                        userId="me",
                        id=msg_id,
                        format="metadata",
                        metadataHeaders=[
                            "From", "To", "Subject", "Date",
                            "Content-Type", "List-Unsubscribe",
                        ],
                    )
                )

            batch.execute()

            # Parse results
            for msg in batch_results:
                record = _parse_message_metadata(msg)
                if record:
                    all_metadata.append(record)

            processed += len(batch_ids)
            pct = int((processed / total) * 100)
            state.export_status["progress"] = pct
            state.export_status["processed"] = processed
            state.export_status["message"] = (
                f"Downloaded {processed:,}/{total:,} ({pct}%)"
            )

            # Rate limiting every 5 batches
            if (i // batch_size + 1) % 5 == 0:
                time.sleep(0.3)

        # Store results
        state.export_status["data"] = all_metadata
        state.export_status["progress"] = 100
        state.export_status["done"] = True
        state.export_status["message"] = f"Exported {len(all_metadata):,} emails"

    except Exception as e:
        logger.exception("Export error")
        state.export_status["done"] = True
        state.export_status["error"] = str(e)


def _parse_message_metadata(msg: dict) -> dict | None:
    """Parse a Gmail API message response into a flat metadata record."""
    try:
        headers = {
            h["name"]: h["value"]
            for h in msg.get("payload", {}).get("headers", [])
        }

        # Sender
        sender_name, sender_email = get_sender_info(
            msg.get("payload", {}).get("headers", [])
        )

        # Subject
        subject = get_subject(msg.get("payload", {}).get("headers", []))

        # Date
        date_raw = headers.get("Date", "")
        date_iso = ""
        if date_raw:
            try:
                dt = parsedate_to_datetime(date_raw)
                date_iso = dt.isoformat()
            except Exception:
                date_iso = date_raw

        # Labels
        label_ids = msg.get("labelIds", [])

        # Size
        size_bytes = msg.get("sizeEstimate", 0)

        # Attachments: detect from Content-Type or payload parts
        content_type = headers.get("Content-Type", "")
        has_attachment = "mixed" in content_type.lower()
        attachment_names = []

        # Check parts for attachment filenames
        payload = msg.get("payload", {})
        for part in payload.get("parts", []):
            filename = part.get("filename", "")
            if filename:
                has_attachment = True
                attachment_names.append(filename)

        # Unsubscribe
        list_unsub = headers.get("List-Unsubscribe", "")
        has_unsubscribe = bool(list_unsub)
        unsub_url = ""
        if list_unsub:
            import re
            urls = re.findall(r"<(https?://[^>]+)>", list_unsub)
            unsub_url = urls[0] if urls else ""

        return {
            "id": msg.get("id", ""),
            "threadId": msg.get("threadId", ""),
            "subject": subject,
            "from_name": sender_name,
            "from_email": sender_email,
            "date": date_iso,
            "date_raw": date_raw,
            "labels": label_ids,
            "size_bytes": size_bytes,
            "snippet": msg.get("snippet", "")[:150],
            "has_attachment": has_attachment,
            "attachment_names": attachment_names,
            "has_unsubscribe": has_unsubscribe,
            "unsubscribe_url": unsub_url,
        }

    except Exception as e:
        logger.debug(f"Parse error: {e}")
        return None


def get_export_status() -> dict:
    """Get export status (without data)."""
    return {
        "progress": state.export_status.get("progress", 0),
        "processed": state.export_status.get("processed", 0),
        "total": state.export_status.get("total", 0),
        "message": state.export_status.get("message", ""),
        "done": state.export_status.get("done", False),
        "error": state.export_status.get("error"),
    }


def get_export_data() -> list[dict] | None:
    """Get the exported metadata."""
    return state.export_status.get("data")
