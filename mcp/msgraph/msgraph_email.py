# Copyright (C) 2026 realvirtual GmbH
# This file is part of DeskAgent.
# AGPL-3.0-or-later - see LICENSE for details.


"""
Microsoft Graph MCP - Email Module
===================================
Email search, read, and management tools.
"""

import base64
import html as _html
import json
import re
from datetime import datetime, timedelta
from pathlib import Path

try:
    import requests
except ImportError:
    requests = None

from msgraph.base import (
    mcp, require_auth,
    graph_request, MessageFormatter, html_to_text,
    mcp_log,
    GRAPH_BASE_URL, get_access_token,
)

# Inline-Limit per Graph-API: 3 MB. Darueber Upload-Session.
_INLINE_ATTACHMENT_MAX = 3 * 1024 * 1024
# Upload-Session-Chunk: muss Vielfaches von 320 KiB sein (Graph-Anforderung).
_UPLOAD_CHUNK_SIZE = 5 * 320 * 1024  # 1.6 MB

# Import link utilities for link_ref generation
import sys
mcp_root = str(Path(__file__).parent.parent)
if mcp_root not in sys.path:
    sys.path.insert(0, mcp_root)
from _link_utils import make_link_ref, LINK_TYPE_EMAIL
from _untrusted import untrusted_tool, note_removed
from _html_visible import visible_text
from _mcp_api import register_link

# Import shared email utilities
try:
    import sys
    scripts_path = str(Path(__file__).parent.parent.parent / "scripts")
    if scripts_path not in sys.path:
        sys.path.insert(0, scripts_path)
    from email_utils import strip_markdown_fences
except ImportError:
    def strip_markdown_fences(text):
        return text


def _plaintext_to_html(text: str) -> str:
    """Konvertiert Plain-Text zu HTML fuer Graph createReply 'comment'-Param.

    Graph fuegt 'comment' in einen HTML-Body ein; \\n kollabieren dort zu
    Whitespace. Wir escapen Sonderzeichen und mappen Absaetze auf <p>/<br>.

    Das Ergebnis wird in einen Calibri-Wrapper gepackt: Outlook rendert
    'comment'-HTML ohne font-family in seinem Default (Times New Roman),
    nicht in der Hausschrift. Der Wrapper erzwingt Calibri 11pt fuer den
    neu eingefuegten Text; das gequotete Original behaelt seine Schrift.
    """
    if not text:
        return ""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    parts = []
    for paragraph in normalized.split("\n\n"):
        if not paragraph.strip():
            continue
        escaped = _html.escape(paragraph, quote=False).replace("\n", "<br>")
        parts.append(escaped)
    if not parts:
        return ""
    # Absaetze mit einer echten Leerzeile trennen. Outlook (Word-Engine) rendert
    # die Raender von <p> im eingefuegten 'comment'-HTML oft als 0, wodurch alle
    # Absaetze (auch Anrede und Text) ohne Abstand aneinanderkleben. <br><br>
    # erzeugt dagegen zuverlaessig eine Leerzeile zwischen den Absaetzen, waehrend
    # einzelne \n innerhalb eines Absatzes weiterhin nur ein <br> sind.
    body_inner = "<br><br>".join(parts)
    return (
        '<div style="font-family:Calibri,Helvetica,sans-serif;'
        'font-size:11pt;color:#000000">'
        f"{body_inner}</div>"
    )


# =============================================================================
# Helper Functions
# =============================================================================


def _sanitize_search_query(query: str) -> tuple[str, dict]:
    """Clean up search query and extract filter parameters.

    Graph API $search only supports simple keyword searches.
    Complex operators must be converted or moved to $filter.

    Returns:
        (cleaned_query, filter_options)
    """
    filter_opts = {}
    cleaned = query

    # Remove unsupported operators and extract filter info
    # has:attachment -> filter
    if re.search(r'\bhas:attachment\b', cleaned, re.IGNORECASE):
        filter_opts['hasAttachments'] = True
        cleaned = re.sub(r'\bhas:attachment\b', '', cleaned, flags=re.IGNORECASE)

    # received:YYYY-MM-DD..YYYY-MM-DD -> filter (date range)
    date_range = re.search(r'received:(\d{4}-\d{2}-\d{2})\.\.(\d{4}-\d{2}-\d{2})', cleaned)
    if date_range:
        filter_opts['dateFrom'] = date_range.group(1)
        filter_opts['dateTo'] = date_range.group(2)
        cleaned = re.sub(r'received:\d{4}-\d{2}-\d{2}\.\.\d{4}-\d{2}-\d{2}', '', cleaned)

    # Single date: received:YYYY-MM-DD
    single_date = re.search(r'received:(\d{4}-\d{2}-\d{2})', cleaned)
    if single_date:
        filter_opts['dateFrom'] = single_date.group(1)
        filter_opts['dateTo'] = single_date.group(1)
        cleaned = re.sub(r'received:\d{4}-\d{2}-\d{2}', '', cleaned)

    # Remove unsupported operators (AND, OR, subject:, from:, etc.)
    # These don't work in $search, convert to simple keywords
    cleaned = re.sub(r'\bAND\b', ' ', cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r'\bOR\b', ' ', cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r'subject:', '', cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r'from:', '', cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r'to:', '', cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r'body:', '', cleaned, flags=re.IGNORECASE)

    # Remove parentheses (not supported)
    cleaned = re.sub(r'[()]', ' ', cleaned)

    # Remove ALL quotes - Graph API $search wraps the entire query in quotes,
    # so internal quotes cause syntax errors (400 Bad Request)
    # e.g. '"newsletter" OR "spam"' -> 'newsletter spam' -> $search="newsletter spam"
    cleaned = cleaned.replace('"', '')

    # Clean up whitespace
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()

    return cleaned, filter_opts


# =============================================================================
# MCP Tools - Email Search
# =============================================================================

@mcp.tool()
@require_auth
@untrusted_tool("msgraph")
def graph_search_emails(query: str, limit: int = 50, mailbox: str = None,
                        has_attachments: bool = None, date_from: str = None, date_to: str = None) -> str:
    """Search emails using Microsoft Graph API (server-side search).

    This searches ALL emails on Exchange server, not just locally cached ones.

    IMPORTANT: Use simple keyword searches only! Complex operators don't work.

    Args:
        query: Simple keyword search (words, email addresses, phrases)
               GOOD: "EnBW Rechnung", "invoice adobe", "john@example.com"
               BAD: "subject:invoice AND from:adobe" (operators don't work!)
        limit: Maximum results (default: 50, max: 250)
        mailbox: Optional mailbox to search (default: signed-in user)
        has_attachments: Filter to emails with attachments only (optional)
        date_from: Filter emails from this date, format YYYY-MM-DD (optional)
        date_to: Filter emails until this date, format YYYY-MM-DD (optional)

    Returns:
        List of matching emails with date, sender, and subject
    """
    try:
        limit = min(limit, 250)

        # Build search endpoint
        if mailbox:
            endpoint = f"/users/{mailbox}/messages"
        else:
            endpoint = "/me/messages"

        # Sanitize query - remove unsupported operators
        cleaned_query, extracted_filters = _sanitize_search_query(query)
        if cleaned_query != query:
            mcp_log(f"[MsGraph] Query sanitized: '{query}' -> '{cleaned_query}'")

        # Merge extracted filters with explicit parameters (explicit wins)
        if has_attachments is None and 'hasAttachments' in extracted_filters:
            has_attachments = extracted_filters['hasAttachments']
        if date_from is None and 'dateFrom' in extracted_filters:
            date_from = extracted_filters['dateFrom']
        if date_to is None and 'dateTo' in extracted_filters:
            date_to = extracted_filters['dateTo']

        # Build filter conditions
        filter_parts = []
        if has_attachments:
            filter_parts.append("hasAttachments eq true")
        if date_from:
            filter_parts.append(f"receivedDateTime ge {date_from}T00:00:00Z")
        if date_to:
            filter_parts.append(f"receivedDateTime le {date_to}T23:59:59Z")

        # Use $search for keyword query (server-side search)
        # NOTE: $search CANNOT be combined with $orderby (Graph API limitation)
        # NOTE: $search CAN be combined with $filter
        params = {
            "$top": limit,
            "$select": "id,subject,from,receivedDateTime,isRead,hasAttachments,parentFolderId,conversationId"
        }

        # Only add $search if we have keywords
        if cleaned_query:
            params["$search"] = f'"{cleaned_query}"'

        # Add $filter if we have filter conditions
        if filter_parts:
            params["$filter"] = " and ".join(filter_parts)
            # When using $filter without $search, we can use $orderby
            if not cleaned_query:
                params["$orderby"] = "receivedDateTime desc"

        search_desc = cleaned_query or "(filter only)"
        if filter_parts:
            search_desc += f" [filter: {', '.join(filter_parts)}]"
        mcp_log(f"[MsGraph] Searching: {search_desc}")

        result = graph_request(endpoint, params=params)

        messages = result.get("value", [])

        # Sort by date (newest first) - must be done client-side since $orderby doesn't work with $search
        messages.sort(key=lambda m: m.get("receivedDateTime", ""), reverse=True)

        if not messages:
            return f"No emails found for '{query}'"

        # Format results using MessageFormatter
        formatted = []
        for msg in messages:
            try:
                formatted.append(MessageFormatter.format_email_list_item(msg, show_id=True))
            except Exception as e:
                mcp_log(f"[MsGraph] Format error: {e}")
                continue

        return f"Search results for '{query}' ({len(messages)} emails, via Microsoft Graph):\n" + "\n".join(formatted)

    except Exception as e:
        return f"ERROR: {e}"


@mcp.tool()
@require_auth
@untrusted_tool("msgraph")
def graph_get_recent_emails(days: int = 7, limit: int = 50, mailbox: str = None, inbox_only: bool = True, exclude_categories: str = None) -> str:
    """Get recent emails from the last N days via Microsoft Graph.

    Args:
        days: Number of days to look back (default: 7)
        limit: Maximum results (default: 50)
        mailbox: Optional mailbox (default: signed-in user)
        inbox_only: If True (default), only query Inbox folder. If False, query all folders.
        exclude_categories: Comma-separated category names to exclude (e.g., "IsDone,Processed")

    Returns:
        List of recent emails with date, sender, subject
    """
    try:
        limit = min(limit, 250)
        since_date = (datetime.utcnow() - timedelta(days=days)).isoformat() + "Z"

        if mailbox:
            if inbox_only:
                endpoint = f"/users/{mailbox}/mailFolders/Inbox/messages"
            else:
                endpoint = f"/users/{mailbox}/messages"
        else:
            if inbox_only:
                endpoint = "/me/mailFolders/Inbox/messages"
            else:
                endpoint = "/me/messages"

        # Build filter with optional category exclusion
        filter_parts = [f"receivedDateTime ge {since_date}"]

        if exclude_categories:
            # Exclude emails with any of the specified categories
            for cat in exclude_categories.split(","):
                cat = cat.strip()
                if cat:
                    filter_parts.append(f"NOT categories/any(c:c eq '{cat}')")

        params = {
            "$filter": " and ".join(filter_parts),
            "$top": limit,
            "$select": "id,subject,from,receivedDateTime,isRead,hasAttachments,conversationId,categories",
            "$orderby": "receivedDateTime desc"
        }

        result = graph_request(endpoint, params=params)
        messages = result.get("value", [])

        if not messages:
            folder_info = "Inbox" if inbox_only else "all folders"
            return f"No emails in the last {days} days ({folder_info})"

        # Format results using MessageFormatter
        formatted = [MessageFormatter.format_email_list_item(msg, show_id=True) for msg in messages]

        folder_info = "Inbox only" if inbox_only else "all folders"
        return f"Recent emails (last {days} days, {len(messages)} found, {folder_info}):\n" + "\n".join(formatted)

    except Exception as e:
        return f"ERROR: {e}"


@mcp.tool()
@require_auth
@untrusted_tool("msgraph")
def graph_get_email(message_id: str, mailbox: str = None) -> str:
    """Get full email content by message ID.

    Args:
        message_id: The email message ID (from search results)
        mailbox: Optional mailbox (default: signed-in user)

    Returns:
        Full email content including body
    """
    try:
        if mailbox:
            endpoint = f"/users/{mailbox}/messages/{message_id}"
        else:
            endpoint = f"/me/messages/{message_id}"

        params = {
            "$select": "id,subject,from,toRecipients,ccRecipients,receivedDateTime,body,hasAttachments,attachments"
        }

        msg = graph_request(endpoint, params=params)

        # Format email using MessageFormatter
        from_str = MessageFormatter.format_email_address(msg.get("from", {}))
        to_list = [r.get("emailAddress", {}).get("address", "") for r in msg.get("toRecipients", [])]
        cc_list = [r.get("emailAddress", {}).get("address", "") for r in msg.get("ccRecipients", [])]

        body = msg.get("body", {})
        body_content = body.get("content", "")

        # Convert HTML to the text a reader actually sees: hidden content
        # (display:none, white-on-white, comments, <style>, ...) is dropped and
        # counted in the untrusted-content frame header.
        if body.get("contentType") == "html":
            body_content, hidden_removed = visible_text(body_content)
            note_removed(hidden_removed)

        output = f"""From: {from_str}
To: {', '.join(to_list)}
Cc: {', '.join(cc_list) if cc_list else '-'}
Date: {msg.get('receivedDateTime', '')}
Subject: {msg.get('subject', '')}
Attachments: {'Yes' if msg.get('hasAttachments') else 'No'}

{body_content[:5000]}"""

        return output

    except Exception as e:
        return f"ERROR: {e}"


# Strict address pattern for graph_get_email_headers (plan-2697 P4). Graph passes
# these fields through from the sender, so anything that is not a plain
# local@domain (spaces, control characters, <>, ',', ';', quotes, display names,
# several addresses in one field) is dropped, never passed on.
_HEADER_ADDRESS_RE = re.compile(
    r"[a-z0-9!#$%&*+/=?^_`{|}~-]+(?:\.[a-z0-9!#$%&*+/=?^_`{|}~-]+)*"
    r"@[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+"
)
_HEADER_ADDRESS_MAX = 254
_HEADER_LOCAL_MAX = 64


def _clean_header_address(value):
    """Return the lower-cased address if it is a strict local@domain, else None."""
    if not isinstance(value, str):
        return None
    address = value.strip().lower()
    if not address or len(address) > _HEADER_ADDRESS_MAX:
        return None
    if _HEADER_ADDRESS_RE.fullmatch(address) is None:
        return None
    if len(address.split("@", 1)[0]) > _HEADER_LOCAL_MAX:
        return None
    return address


def _header_address_of(entry):
    """emailAddress.address of a Graph recipient entry (None if absent)."""
    if not isinstance(entry, dict):
        return None
    email = entry.get("emailAddress")
    if not isinstance(email, dict):
        return None
    return email.get("address")


def _extract_header_addresses(msg: dict) -> dict:
    """Build {"from", "to", "cc", "dropped"} from a Graph message.

    Only emailAddress.address is read - never display names, subject or body.
    """
    dropped = 0

    sender = None
    raw_from = _header_address_of(msg.get("from"))
    if raw_from not in (None, ""):
        sender = _clean_header_address(raw_from)
        if sender is None:
            dropped += 1

    def recipients(field):
        nonlocal dropped
        result = []
        entries = msg.get(field) or []
        if not isinstance(entries, list):
            dropped += 1
            return result
        for entry in entries:
            address = _clean_header_address(_header_address_of(entry))
            if address is None:
                dropped += 1
            elif address not in result:
                result.append(address)
        return result

    return {
        "from": sender,
        "to": recipients("toRecipients"),
        "cc": recipients("ccRecipients"),
        "dropped": dropped,
    }


@mcp.tool()
@require_auth
def graph_get_email_headers(message_id: str, mailbox: str = None) -> str:
    """Get the sender and recipient addresses of an email as structured JSON.

    Read-only. Returns only the addresses from the structured header fields
    (from, toRecipients, ccRecipients) - no subject, no body, no display names.
    Every address is stripped, lower-cased, de-duplicated per list and checked
    strictly (plain local@domain, max. 254 characters); anything else is dropped
    and counted in "dropped".

    This result is intentionally NOT framed as untrusted content and NOT
    anonymized by the proxy, so guard collectors can read the real addresses.

    Args:
        message_id: The email message ID (from search results)
        mailbox: Optional mailbox (default: signed-in user)

    Returns:
        JSON: {"from": "a@x.y" | null, "to": [...], "cc": [...], "dropped": N}
        or {"error": "..."}
    """
    try:
        if mailbox:
            endpoint = f"/users/{mailbox}/messages/{message_id}"
        else:
            endpoint = f"/me/messages/{message_id}"

        params = {"$select": "from,toRecipients,ccRecipients"}
        msg = graph_request(endpoint, params=params)
        if not isinstance(msg, dict):
            return json.dumps({"error": "unexpected Graph response"})
        if "error" in msg:
            error = msg["error"]
            message = error.get("message", "Unknown error") if isinstance(error, dict) else str(error)
            return json.dumps({"error": message})

        return json.dumps(_extract_header_addresses(msg))

    except Exception as e:
        return json.dumps({"error": f"{type(e).__name__}: {e}"})


@mcp.tool()
@require_auth
@untrusted_tool("msgraph")
def graph_get_attachments(message_id: str, mailbox: str = None) -> str:
    """List attachments of an email.

    Args:
        message_id: The email message ID (from search results)
        mailbox: Optional mailbox (default: signed-in user)

    Returns:
        List of attachments with index, name, and size
    """
    try:
        if mailbox:
            endpoint = f"/users/{mailbox}/messages/{message_id}/attachments"
        else:
            endpoint = f"/me/messages/{message_id}/attachments"

        result = graph_request(endpoint)
        attachments = result.get("value", [])

        if not attachments:
            return "No attachments"

        formatted = []
        for i, att in enumerate(attachments):
            name = att.get("name", "Unknown")
            size = att.get("size", 0)
            content_type = att.get("contentType", "")
            att_id = att.get("id", "")

            size_str = f"{size / 1024:.1f} KB" if size < 1024 * 1024 else f"{size / 1024 / 1024:.1f} MB"
            # IMPORTANT: Do NOT truncate attachment IDs - they are needed for download!
            formatted.append(f"[{i}] {name} ({size_str})\n    attachment_id: {att_id}")

        return f"Attachments ({len(attachments)}):\n" + "\n".join(formatted)

    except Exception as e:
        return f"ERROR: {e}"


# =============================================================================
# Attachment file names (plan-2697 P4): confine downloads to the target folder
# =============================================================================

_WINDOWS_RESERVED_NAMES = (
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in "123456789\u00b9\u00b2\u00b3"}
    | {f"LPT{i}" for i in "123456789\u00b9\u00b2\u00b3"}
)
# Characters Windows does not allow in file names. ':' would also open an
# alternate data stream (name:stream), '/' and '\\' are path separators.
_WINDOWS_INVALID_CHARS = set('<>:"|?*/\\')
# Bidirectional/invisible formatting characters that disguise a name
# ("invoice\u202efdp.exe" displays as "invoiceexe.pdf").
_DISGUISE_CHARS = set(
    "\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069\u061c"
)
_MAX_DUPLICATE_SUFFIX = 999


def _safe_attachment_name(name) -> str:
    """Return a safe bare file name for an attachment, or raise ValueError.

    Rejected: empty names, names of only dots/spaces, absolute paths, drive
    letters (also 'C:x'), '..' path components, control characters, bidi/invisible
    formatting characters (e.g. U+202E), ':' (alternate data streams), other
    characters Windows forbids, trailing dots/spaces (Windows strips them silently)
    and reserved Windows device names (CON, PRN, AUX, NUL, COM1-9, LPT1-9, also
    with an extension, any case). A harmless relative path such as 'sub/a.pdf'
    is reduced to its last component ('a.pdf').
    """
    from pathlib import PurePosixPath, PureWindowsPath

    if not isinstance(name, str) or not name.strip(" ."):
        raise ValueError("attachment name is empty or consists only of dots/spaces")

    for ch in name:
        if ord(ch) < 32 or ord(ch) == 127 or 0x80 <= ord(ch) < 0xA0:
            raise ValueError("attachment name contains a control character")
        if ch in _DISGUISE_CHARS:
            raise ValueError(f"attachment name contains a disguising formatting character (U+{ord(ch):04X})")

    win = PureWindowsPath(name)
    if win.drive or win.root or PurePosixPath(name).is_absolute():
        raise ValueError("attachment name is an absolute path or contains a drive letter")

    parts = [p for p in re.split(r"[\\/]", name)]
    if any(p.strip() == ".." for p in parts):
        raise ValueError("attachment name contains a '..' path component")

    # Last component under both Windows and POSIX rules
    safe = PurePosixPath(PureWindowsPath(name).name).name

    if not safe.strip(" ."):
        raise ValueError("attachment name is empty or consists only of dots/spaces")
    if ":" in safe:
        raise ValueError("attachment name contains ':' (alternate data stream)")
    bad = sorted(set(safe) & _WINDOWS_INVALID_CHARS)
    if bad:
        raise ValueError(f"attachment name contains characters not allowed on Windows: {''.join(bad)}")
    if safe != safe.rstrip(" ."):
        raise ValueError("attachment name ends with a dot or space")
    stem = safe.split(".", 1)[0].rstrip(" ").upper()
    if stem in _WINDOWS_RESERVED_NAMES:
        raise ValueError(f"attachment name is a reserved Windows device name ({stem})")
    return safe


def _confined_target(save_dir: Path, safe_name: str) -> Path:
    """Return save_dir/safe_name if it resolves inside save_dir, else raise ValueError."""
    base = save_dir.resolve()
    target = (save_dir / safe_name).resolve()
    if target.parent != base or not target.is_relative_to(base):
        raise ValueError("attachment target would leave the save folder")
    return target


def _write_attachment_file(save_dir: Path, safe_name: str, content: bytes) -> Path:
    """Write content to save_dir without overwriting anything.

    An existing file is never replaced: the name gets a numbered suffix
    ('report (1).pdf', 'report (2).pdf', ...). Exclusive create ('xb') makes this
    race-free against another writer.
    """
    stem, dot, ext = safe_name.rpartition(".")
    if not dot or not stem:
        stem, ext = safe_name, ""
    else:
        ext = "." + ext

    for i in range(_MAX_DUPLICATE_SUFFIX + 1):
        candidate = safe_name if i == 0 else f"{stem} ({i}){ext}"
        target = _confined_target(save_dir, candidate)
        try:
            with open(target, "xb") as f:
                f.write(content)
            return target
        except FileExistsError:
            continue
    raise FileExistsError(
        f"{safe_name} and {_MAX_DUPLICATE_SUFFIX} numbered variants already exist in {save_dir}")


@mcp.tool()
@require_auth
@untrusted_tool("msgraph")
def graph_download_attachment(message_id: str, attachment_id: str, save_path: str = None, mailbox: str = None) -> str:
    """Download an email attachment.

    Args:
        message_id: The email message ID
        attachment_id: The attachment ID (from graph_get_attachments - use FULL ID!)
        save_path: Directory to save the file (default: current directory)
        mailbox: Optional mailbox (default: signed-in user)

    The file always lands directly in save_path. The attachment name is reduced to
    a bare file name; absolute names, drive letters, '..', control/bidi characters,
    ':' (alternate data streams) and reserved Windows names (CON, NUL, COM1, ...)
    are rejected and nothing is written. An existing file is never overwritten:
    the new file gets a numbered suffix such as 'report (1).pdf'.

    Returns:
        SUCCESS: file path and size if download verified
        ERROR: detailed error message if failed
    """
    try:
        if mailbox:
            endpoint = f"/users/{mailbox}/messages/{message_id}/attachments/{attachment_id}"
        else:
            endpoint = f"/me/messages/{message_id}/attachments/{attachment_id}"

        mcp_log(f"[MsGraph] Downloading attachment: {attachment_id[:50]}...")
        result = graph_request(endpoint)

        name = result.get("name", "attachment")
        content_bytes = result.get("contentBytes", "")

        # Validate the name before anything touches the disk
        try:
            safe_name = _safe_attachment_name(name)
        except ValueError as e:
            mcp_log(f"[MsGraph] Attachment rejected, nothing written: {e} (name={name!r})")
            return f"ERROR: Unsafe attachment name {name!r} rejected, nothing written: {e}"

        if not content_bytes:
            return "ERROR: No content in attachment (empty response from API)"

        # Decode base64 content
        import base64
        try:
            file_content = base64.b64decode(content_bytes)
        except Exception as e:
            return f"ERROR: Failed to decode attachment content: {e}"

        if len(file_content) == 0:
            return "ERROR: Decoded content is empty"

        # Determine save path
        if save_path:
            save_dir = Path(save_path)
        else:
            save_dir = Path.cwd()

        # Final containment check before creating or writing anything
        try:
            _confined_target(save_dir, safe_name)
        except ValueError as e:
            return f"ERROR: Unsafe attachment name {name!r} rejected, nothing written: {e}"

        save_dir.mkdir(parents=True, exist_ok=True)

        # Write file (confined to save_dir, never overwrites an existing file)
        try:
            file_path = _write_attachment_file(save_dir, safe_name, file_content)
        except ValueError as e:
            return f"ERROR: Unsafe attachment name {name!r} rejected, nothing written: {e}"

        # VERIFY file was actually saved
        if not file_path.exists():
            return f"ERROR: File write failed - {file_path} does not exist after write"

        actual_size = file_path.stat().st_size
        if actual_size != len(file_content):
            return f"ERROR: File size mismatch - expected {len(file_content)}, got {actual_size}"

        mcp_log(f"[MsGraph] Downloaded: {file_path} ({actual_size} bytes)")
        return f"SUCCESS: Downloaded and verified: {file_path} ({actual_size} bytes)"

    except requests.exceptions.HTTPError as e:
        return f"ERROR: HTTP {e.response.status_code} - {e.response.reason}. Check message_id and attachment_id are correct and complete."
    except Exception as e:
        return f"ERROR: {type(e).__name__}: {e}"


@mcp.tool()
@require_auth
def graph_list_mailboxes() -> str:
    """List available mailboxes/shared mailboxes the user has access to."""
    try:
        # Get user's own mailbox
        user = graph_request("/me")
        mailboxes = [f"- {user.get('mail', user.get('userPrincipalName', 'Primary'))} (primary)"]

        # Note: Listing shared mailboxes requires additional permissions
        # For now, just show the primary mailbox

        return "Available mailboxes:\n" + "\n".join(mailboxes) + "\n\nNote: Use the email address as 'mailbox' parameter to search other mailboxes you have access to."

    except Exception as e:
        return f"ERROR: {e}"


# NOTE: graph_list_folders is now defined in actions.py
# This function remains for internal use if needed, but is not exposed as MCP tool
@require_auth
def _graph_list_folders_internal(mailbox: str = None) -> str:
    """List mail folders (internal use).

    Args:
        mailbox: Optional mailbox (default: signed-in user)

    Returns:
        List of folders with IDs and names
    """
    try:
        if mailbox:
            endpoint = f"/users/{mailbox}/mailFolders"
        else:
            endpoint = "/me/mailFolders"

        params = {"$top": 100}
        result = graph_request(endpoint, params=params)
        folders = result.get("value", [])

        if not folders:
            return "No folders found"

        formatted = []
        for f in folders:
            folder_id = f.get("id", "")
            name = f.get("displayName", "Unknown")
            total = f.get("totalItemCount", 0)
            unread = f.get("unreadItemCount", 0)

            formatted.append(f"- {name} ({total} items, {unread} unread) - ID: {folder_id[:15]}...")

        return f"Mail Folders ({len(folders)}):\n" + "\n".join(formatted)

    except Exception as e:
        return f"ERROR: {e}"


@mcp.tool()
@require_auth
@untrusted_tool("msgraph")
def graph_get_folder_emails(folder_name: str, limit: int = 50, mailbox: str = None) -> str:
    """Get emails from a specific folder.

    Use this for work queues like ToOffer, ToPay, DoneInvoices.
    Returns JSON with entry_id for graph_batch_email_actions().

    Args:
        folder_name: Folder name (e.g., "ToOffer", "ToPay", "Inbox")
        limit: Maximum results (default: 50)
        mailbox: Optional mailbox (default: signed-in user)

    Returns:
        JSON array of emails with id, subject, sender, received, has_attachments
    """
    import json

    try:
        # First, find the folder by name
        if mailbox:
            folders_endpoint = f"/users/{mailbox}/mailFolders"
        else:
            folders_endpoint = "/me/mailFolders"

        # Get all folders (including child folders)
        params = {"$top": 200}
        folders_result = graph_request(folders_endpoint, params=params)
        folders = folders_result.get("value", [])

        # Also check child folders (one level deep)
        for parent in folders[:]:
            child_endpoint = f"{folders_endpoint}/{parent['id']}/childFolders"
            try:
                child_result = graph_request(child_endpoint, params={"$top": 50})
                folders.extend(child_result.get("value", []))
            except (requests.RequestException, KeyError, ValueError):
                pass  # No child folders or no access

        # Find matching folder (case-insensitive)
        folder_id = None
        folder_display_name = None
        for f in folders:
            if f.get("displayName", "").lower() == folder_name.lower():
                folder_id = f.get("id")
                folder_display_name = f.get("displayName")
                break

        if not folder_id:
            # List available folders for help
            available = [f.get("displayName") for f in folders if f.get("displayName")]
            return json.dumps({
                "error": f"Folder '{folder_name}' not found",
                "available_folders": available[:20],
                "emails": []
            }, indent=2)

        # Get emails from the folder
        if mailbox:
            messages_endpoint = f"/users/{mailbox}/mailFolders/{folder_id}/messages"
        else:
            messages_endpoint = f"/me/mailFolders/{folder_id}/messages"

        params = {
            "$top": min(limit, 250),
            "$select": "id,subject,from,receivedDateTime,isRead,hasAttachments,conversationId,flag,webLink,categories",
            # PidTagLastVerbExecuted (0x1081): liefert den Outlook-"Beantwortet"-Marker mit,
            # damit Triage Regel 1 ("schon beantwortet?") ohne teure Sent-Items-Suche auskommt.
            "$expand": "singleValueExtendedProperties($filter=id eq 'Integer 0x1081')",
            "$orderby": "receivedDateTime desc"
        }

        result = graph_request(messages_endpoint, params=params)
        messages = result.get("value", [])

        if not messages:
            return json.dumps({
                "folder": folder_display_name,
                "count": 0,
                "emails": []
            }, indent=2)

        emails = []
        for msg in messages:
            sender_data = msg.get("from", {}).get("emailAddress", {})
            flag_status = msg.get("flag", {}).get("flagStatus", "notFlagged")
            msg_id = msg.get("id", "")

            # Outlook-"Beantwortet"-Marker aus PidTagLastVerbExecuted (0x1081):
            # 102 = beantwortet, 103 = allen geantwortet, 104 = weitergeleitet.
            # Spart die Sent-Items-Suche pro Mail (rv-triage Regel 1).
            last_verb = 0
            for p in (msg.get("singleValueExtendedProperties") or []):
                if str(p.get("id", "")).lower().endswith("0x1081"):
                    try:
                        last_verb = int(p.get("value", 0))
                    except (TypeError, ValueError):
                        last_verb = 0
            replied = last_verb in (102, 103)

            # V2 Link System: Register URL, only expose link_ref to AI
            link_ref = make_link_ref(msg_id, LINK_TYPE_EMAIL)
            web_link = msg.get("webLink", "")
            if web_link:
                register_link(link_ref, web_link)

            emails.append({
                "id": msg_id,
                "link_ref": link_ref,
                "entry_id": msg_id,  # Alias for compatibility with batch_email_actions
                "conversation_id": msg.get("conversationId", ""),  # For thread deduplication
                "subject": msg.get("subject", "(No subject)"),
                "sender_name": sender_data.get("name", "Unknown"),
                "sender_email": sender_data.get("address", ""),
                "received": msg.get("receivedDateTime", "")[:10],  # YYYY-MM-DD
                "is_read": msg.get("isRead", False),
                "has_attachments": msg.get("hasAttachments", False),
                "flag_status": flag_status,  # "notFlagged", "flagged", or "complete"
                "replied": replied,  # True = schon beantwortet (Outlook lastVerb 102/103), spart Sent-Items-Suche
                "categories": msg.get("categories", []),  # Outlook-Kategorien (z.B. Geprueft/ToReply) -> Triage-Skip inkrementell
            })

        return json.dumps({
            "folder": folder_display_name,
            "count": len(emails),
            "emails": emails
        }, indent=2)

    except Exception as e:
        import json
        return json.dumps({"error": str(e), "emails": []}, indent=2)


# NOTE: graph_move_email is now defined in actions.py with better error handling
# This function remains for internal use if needed, but is not exposed as MCP tool
@require_auth
def _graph_move_email_internal(message_id: str, destination_folder: str, mailbox: str = None) -> str:
    """Move an email to a different folder (internal use).

    Args:
        message_id: The email message ID
        destination_folder: Folder ID or well-known name (inbox, drafts, sentitems, deleteditems, archive)
        mailbox: Optional mailbox (default: signed-in user)

    Returns:
        Confirmation or error
    """
    try:
        if mailbox:
            endpoint = f"/users/{mailbox}/messages/{message_id}/move"
        else:
            endpoint = f"/me/messages/{message_id}/move"

        body = {"destinationId": destination_folder}
        result = graph_request(endpoint, method="POST", json_body=body)

        return f"Email moved to {destination_folder}"

    except Exception as e:
        return f"ERROR: {e}"


# NOTE: graph_flag_email is now defined in actions.py with better error handling
# This function remains for internal use if needed, but is not exposed as MCP tool
@require_auth
def _graph_flag_email_internal(message_id: str, flag_status: str = "flagged", mailbox: str = None) -> str:
    """Flag or unflag an email (internal use).

    Args:
        message_id: The email message ID
        flag_status: "flagged", "complete", or "notFlagged"
        mailbox: Optional mailbox (default: signed-in user)

    Returns:
        Confirmation or error
    """
    try:
        if mailbox:
            endpoint = f"/users/{mailbox}/messages/{message_id}"
        else:
            endpoint = f"/me/messages/{message_id}"

        # Map flag status
        status_map = {
            "flagged": "flagged",
            "complete": "complete",
            "notflagged": "notFlagged",
            "clear": "notFlagged"
        }
        flag_value = status_map.get(flag_status.lower(), "flagged")

        body = {
            "flag": {
                "flagStatus": flag_value
            }
        }

        result = graph_request(endpoint, method="PATCH", json_body=body)
        return f"Email flag set to: {flag_value}"

    except Exception as e:
        return f"ERROR: {e}"


@mcp.tool()
@require_auth
def graph_delete_email(message_id: str, mailbox: str = None) -> str:
    """Delete an email (moves to Deleted Items).

    Args:
        message_id: The email message ID
        mailbox: Optional mailbox (default: signed-in user)

    Returns:
        Confirmation or error
    """
    try:
        if mailbox:
            endpoint = f"/users/{mailbox}/messages/{message_id}"
        else:
            endpoint = f"/me/messages/{message_id}"

        graph_request(endpoint, method="DELETE")
        return "Email deleted"

    except Exception as e:
        return f"ERROR: {e}"


def _message_base(message_id: str = None, mailbox: str = None) -> str:
    """Build Graph endpoint base for a (potentially shared-mailbox) message.

    Args:
        message_id: Optional message ID. If omitted, returns the messages collection base.
        mailbox: Optional mailbox UPN (z.B. info@firma.de). None -> /me.
    """
    user_part = f"/users/{mailbox}" if mailbox else "/me"
    if message_id:
        return f"{user_part}/messages/{message_id}"
    return f"{user_part}/messages"


def _attach_file_to_draft(draft_id: str, mailbox: str, file_path: Path) -> tuple[bool, str]:
    """Attach a single file to an existing draft.

    Uses inline base64 for files <= 3 MB, upload session for larger files.

    Returns:
        (success, info_message)
    """
    if not file_path.exists() or not file_path.is_file():
        return False, f"{file_path.name}: Datei nicht gefunden"

    size = file_path.stat().st_size
    base = _message_base(draft_id, mailbox)

    if size <= _INLINE_ATTACHMENT_MAX:
        try:
            content_b64 = base64.b64encode(file_path.read_bytes()).decode("ascii")
            attachment = {
                "@odata.type": "#microsoft.graph.fileAttachment",
                "name": file_path.name,
                "contentBytes": content_b64,
            }
            graph_request(f"{base}/attachments", method="POST", json_body=attachment)
            return True, f"{file_path.name} ({size:,} B, inline)"
        except Exception as e:
            return False, f"{file_path.name}: {e}"

    # Upload session for large files
    if requests is None:
        return False, f"{file_path.name}: requests fehlt - kann grosse Datei nicht hochladen"

    try:
        session_resp = graph_request(
            f"{base}/attachments/createUploadSession",
            method="POST",
            json_body={
                "AttachmentItem": {
                    "attachmentType": "file",
                    "name": file_path.name,
                    "size": size,
                }
            },
        )
        upload_url = session_resp.get("uploadUrl")
        if not upload_url:
            return False, f"{file_path.name}: Upload-Session fehlgeschlagen"

        with file_path.open("rb") as fh:
            offset = 0
            while offset < size:
                chunk = fh.read(_UPLOAD_CHUNK_SIZE)
                if not chunk:
                    break
                end = offset + len(chunk) - 1
                headers = {
                    "Content-Length": str(len(chunk)),
                    "Content-Range": f"bytes {offset}-{end}/{size}",
                }
                # Pre-authenticated URL - kein Bearer-Header erlaubt
                resp = requests.put(upload_url, headers=headers, data=chunk, timeout=300)
                if resp.status_code not in (200, 201, 202):
                    return False, f"{file_path.name}: HTTP {resp.status_code} {resp.text[:200]}"
                offset = end + 1

        return True, f"{file_path.name} ({size:,} B, upload-session)"

    except Exception as e:
        return False, f"{file_path.name}: {e}"


def _attach_files_to_draft(draft_id: str, mailbox: str, paths_str: str) -> list[str]:
    """Attach multiple files (comma-separated paths) to a draft.

    Returns list of status lines for each attempted attachment.
    """
    if not paths_str:
        return []

    results = []
    for raw in paths_str.split(","):
        path_str = raw.strip().strip('"').strip("'")
        if not path_str:
            continue
        ok, info = _attach_file_to_draft(draft_id, mailbox, Path(path_str))
        prefix = "  + " if ok else "  ! "
        results.append(prefix + info)

    return results


@mcp.tool()
@require_auth
def graph_create_draft(
    to: str,
    subject: str,
    body: str,
    cc: str = None,
    mailbox: str = None,
    attachments: str = None,
) -> str:
    """Create an email draft (does NOT send).

    Args:
        to: Recipient email address(es), comma-separated
        subject: Email subject
        body: Email body (plain text)
        cc: Optional CC recipients, comma-separated
        mailbox: Optional shared mailbox UPN (e.g. "info@firma.de").
                 Default: signed-in user. Erforderlich, damit der Draft im
                 Drafts-Ordner der Shared Mailbox landet (nicht beim User).
        attachments: Optional comma-separated absolute file paths to attach.
                     Files <=3MB werden inline (Base64) angehaengt, groessere
                     ueber Graph Upload-Session.

    Returns:
        Draft ID + Anhang-Status oder Fehler
    """
    try:
        to_recipients = [{"emailAddress": {"address": addr.strip()}} for addr in to.split(",")]
        cc_recipients = [{"emailAddress": {"address": addr.strip()}} for addr in cc.split(",")] if cc else []

        message = {
            "subject": subject,
            "body": {
                "contentType": "text",
                "content": body
            },
            "toRecipients": to_recipients,
            "ccRecipients": cc_recipients,
            "isDraft": True
        }
        if mailbox:
            # A draft in a shared mailbox has no sender otherwise, and Outlook then sends it
            # from the signed-in account instead of the shared mailbox.
            message["from"] = {"emailAddress": {"address": mailbox}}

        endpoint = _message_base(mailbox=mailbox)
        result = graph_request(endpoint, method="POST", json_body=message)
        draft_id = result.get("id", "")

        if not draft_id:
            return "ERROR: Draft-ID nicht erhalten"

        location = f"{mailbox}/Drafts" if mailbox else "Drafts"
        lines = [f"Draft created in {location}. ID: {draft_id}"]

        if attachments:
            attach_results = _attach_files_to_draft(draft_id, mailbox, attachments)
            if attach_results:
                lines.append("Anhaenge:")
                lines.extend(attach_results)

        return "\n".join(lines)

    except Exception as e:
        return f"ERROR: {e}"


@mcp.tool()
@require_auth
def graph_create_reply_draft(
    message_id: str,
    body: str,
    reply_all: bool = True,
    mailbox: str = None,
    attachments: str = None,
) -> str:
    """Create a reply draft (does NOT send).

    Automatically cleans up markdown code fences from LLM output.

    Args:
        message_id: The email message ID to reply to
        body: Reply body text
        reply_all: If True, reply to all recipients (default: True)
        mailbox: Optional shared mailbox UPN (e.g. "info@firma.de").
                 Default: signed-in user. Reply-Draft landet im Drafts-Ordner
                 dieser Mailbox.
        attachments: Optional comma-separated absolute file paths to attach.

    Returns:
        Draft ID + Anhang-Status oder Fehler
    """
    # Clean markdown fences from agent output
    body = strip_markdown_fences(body) if body else ""
    # Graph fuegt 'comment' in HTML-Body ein -> Plain-Text muss HTML werden,
    # sonst kollabieren \n zu Whitespace (Textwand in Outlook).
    body_html = _plaintext_to_html(body)

    try:
        base = _message_base(message_id, mailbox)

        # Microsoft Graph akzeptiert einen 'comment'-Param direkt bei
        # createReply/createReplyAll - Server fuegt den Text VOR das
        # gequotete Original ein. Atomar, kein PATCH-Hack noetig.
        # Doku: https://learn.microsoft.com/graph/api/message-createreplyall
        endpoint = f"{base}/createReplyAll" if reply_all else f"{base}/createReply"
        payload: dict = {}
        if body_html:
            payload["comment"] = body_html

        result = graph_request(endpoint, method="POST", json_body=payload)
        draft_id = result.get("id", "")

        # Fallback: Graph kann auch 202 Accepted ohne Body antworten.
        # Dann ist die Draft-ID nicht im Response - wir holen den neuesten
        # Draft aus dem Drafts-Ordner (defensive, sollte selten greifen).
        if not draft_id:
            drafts_base = _message_base(mailbox=mailbox)
            mailfolders_prefix = (
                f"/users/{mailbox}" if mailbox else "/me"
            )
            try:
                drafts = graph_request(
                    f"{mailfolders_prefix}/mailFolders/drafts/messages"
                    f"?$top=1&$orderby=createdDateTime desc",
                )
                items = drafts.get("value", [])
                if items:
                    draft_id = items[0].get("id", "")
            except Exception:
                pass

        if not draft_id:
            return (
                "ERROR: Draft-ID konnte nicht ermittelt werden. "
                "Reply wurde evtl. erstellt - bitte im Drafts-Ordner pruefen."
            )

        if mailbox:
            # Same as graph_create_draft: send from the shared mailbox, not the signed-in user.
            graph_request(_message_base(draft_id, mailbox), method="PATCH",
                          json_body={"from": {"emailAddress": {"address": mailbox}}})

        location = f"{mailbox}/Drafts" if mailbox else "Drafts"
        lines = [f"Reply draft created in {location}. ID: {draft_id}"]
        if body_html:
            lines.append(f"Body: {len(body)} Zeichen eingefuegt via 'comment'-Param")

        if attachments:
            attach_results = _attach_files_to_draft(draft_id, mailbox, attachments)
            if attach_results:
                lines.append("Anhaenge:")
                lines.extend(attach_results)

        return "\n".join(lines)

    except Exception as e:
        return f"ERROR: {e}"


@mcp.tool()
@require_auth
def graph_mark_read(message_id: str, is_read: bool = True, mailbox: str = None) -> str:
    """Mark an email as read or unread.

    Args:
        message_id: The email message ID
        is_read: True to mark as read, False for unread
        mailbox: Optional mailbox (default: signed-in user)

    Returns:
        Confirmation or error
    """
    try:
        if mailbox:
            endpoint = f"/users/{mailbox}/messages/{message_id}"
        else:
            endpoint = f"/me/messages/{message_id}"

        body = {"isRead": is_read}
        graph_request(endpoint, method="PATCH", json_body=body)

        return f"Email marked as {'read' if is_read else 'unread'}"

    except Exception as e:
        return f"ERROR: {e}"


@mcp.tool()
@require_auth
@untrusted_tool("msgraph")
def graph_get_flagged_emails(limit: int = 50, include_completed: bool = False,
                              mailbox: str = None, exclude_folders: list = None) -> str:
    """Get flagged emails via Microsoft Graph API.

    Use this to "select" emails for processing - flag them in any Outlook client
    (web, mobile, desktop), then retrieve them here.

    Args:
        limit: Maximum results (default: 50)
        include_completed: Include completed flags (default: False, only active flags)
        mailbox: Optional mailbox (default: signed-in user)
        exclude_folders: List of folder names to exclude (default: ["Done"] - emails in
                        these folders are filtered out). Pass empty list [] to include all.

    Returns:
        JSON with flagged emails: {"flagged": [...], "completed": [...]}
        Each email has: id, subject, sender, received, flag_status, has_attachments
    """
    # Default: exclude Done folder (already processed emails)
    if exclude_folders is None:
        exclude_folders = ["Done"]
    import json

    try:
        limit = min(limit, 250)

        if mailbox:
            endpoint = f"/users/{mailbox}/messages"
        else:
            endpoint = "/me/messages"

        # Filter for flagged emails
        if include_completed:
            filter_query = "flag/flagStatus ne 'notFlagged'"
        else:
            filter_query = "flag/flagStatus eq 'flagged'"

        params = {
            "$filter": filter_query,
            "$top": limit,
            "$select": "id,subject,from,receivedDateTime,flag,hasAttachments,conversationId,parentFolderId,webLink"
            # Note: $orderby not supported with flag/flagStatus filter - sort in Python
        }

        result = graph_request(endpoint, params=params)
        messages = result.get("value", [])

        # Sort by receivedDateTime desc (newest first)
        messages.sort(key=lambda m: m.get("receivedDateTime", ""), reverse=True)

        # Build folder ID to name lookup
        folder_lookup = {}
        try:
            folder_endpoint = f"/users/{mailbox}/mailFolders" if mailbox else "/me/mailFolders"
            folder_result = graph_request(folder_endpoint, params={"$top": 100})
            for f in folder_result.get("value", []):
                folder_lookup[f.get("id", "")] = f.get("displayName", "Unknown")
        except Exception:
            pass  # Folder lookup is optional

        # Separate flagged and completed
        flagged = []
        completed = []
        skipped_folders = 0

        for msg in messages:
            flag_status = msg.get("flag", {}).get("flagStatus", "notFlagged")
            parent_folder_id = msg.get("parentFolderId", "")
            folder_name = folder_lookup.get(parent_folder_id, "")

            # Skip emails in excluded folders
            if exclude_folders and folder_name in exclude_folders:
                skipped_folders += 1
                continue

            msg_id = msg.get("id", "")

            # V2 Link System: Register URL, only expose link_ref to AI
            link_ref = make_link_ref(msg_id, LINK_TYPE_EMAIL)
            web_link = msg.get("webLink", "")
            if web_link:
                register_link(link_ref, web_link)

            email_data = {
                "id": msg_id,
                "link_ref": link_ref,
                "conversation_id": msg.get("conversationId", ""),  # For thread deduplication
                "subject": msg.get("subject", ""),
                "sender": msg.get("from", {}).get("emailAddress", {}).get("address", ""),
                "sender_name": msg.get("from", {}).get("emailAddress", {}).get("name", ""),
                "received": msg.get("receivedDateTime", ""),
                "flag_status": flag_status,
                "has_attachments": msg.get("hasAttachments", False),
                "folder": folder_name,
            }

            if flag_status == "complete":
                completed.append(email_data)
            else:
                flagged.append(email_data)

        output = {
            "flagged": flagged,
            "completed": completed,
            "total": len(flagged) + len(completed),
            "skipped_excluded_folders": skipped_folders
        }

        return json.dumps(output, indent=2, ensure_ascii=False)

    except Exception as e:
        return f"ERROR: {e}"
