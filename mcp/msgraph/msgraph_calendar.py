# Copyright (C) 2026 realvirtual GmbH
# This file is part of DeskAgent.
# AGPL-3.0-or-later - see LICENSE for details.


"""
Microsoft Graph MCP - Calendar Module
======================================
Calendar tools for reading events via Graph API.
"""

import json
import re
from datetime import datetime, timedelta

try:
    import requests
except ImportError:
    requests = None

from msgraph.base import (
    mcp, require_auth,
    graph_request, MessageFormatter,
    mcp_log
)
from _link_utils import make_link_ref, LINK_TYPE_EVENT
from _untrusted import untrusted_tool
from _mcp_api import register_link


# =============================================================================
# Helper Functions
# =============================================================================

def _format_event(event: dict) -> dict:
    """Format calendar event for JSON output."""
    start = event.get("start", {})
    end = event.get("end", {})

    # Parse start/end times
    start_dt = start.get("dateTime", "")
    end_dt = end.get("dateTime", "")
    is_all_day = event.get("isAllDay", False)

    # Format times
    if is_all_day:
        start_formatted = start_dt[:10] if start_dt else ""
        end_formatted = end_dt[:10] if end_dt else ""
        time_display = "Ganztägig"
    else:
        start_formatted = start_dt[:16].replace("T", " ") if start_dt else ""
        end_formatted = end_dt[:16].replace("T", " ") if end_dt else ""
        time_display = f"{start_dt[11:16]} - {end_dt[11:16]}" if start_dt and end_dt else ""

    # Location
    location = event.get("location", {})
    location_str = location.get("displayName", "") if isinstance(location, dict) else str(location)

    # Online meeting
    is_online = event.get("isOnlineMeeting", False)
    online_url = ""
    if is_online:
        online_meeting = event.get("onlineMeeting", {}) or {}
        online_url = online_meeting.get("joinUrl", "")

    event_id = event.get("id", "")

    # V2 Link System: Register URL, only expose link_ref to AI
    link_ref = make_link_ref(event_id, LINK_TYPE_EVENT)
    web_link = event.get("webLink", "")
    if web_link:
        register_link(link_ref, web_link)

    return {
        "id": event_id,
        "link_ref": link_ref,
        "subject": event.get("subject", "(Kein Betreff)"),
        "start": start_formatted,
        "end": end_formatted,
        "time": time_display,
        "is_all_day": is_all_day,
        "location": location_str,
        "is_online": is_online,
        "online_url": online_url,
        "organizer": event.get("organizer", {}).get("emailAddress", {}).get("name", ""),
        "response_status": event.get("responseStatus", {}).get("response", ""),
    }


# =============================================================================
# MCP Tools - Calendar
# =============================================================================

@mcp.tool()
@require_auth
@untrusted_tool("msgraph")
def graph_get_upcoming_events(days: int = 2, mailbox: str = None) -> str:
    """Get upcoming calendar events via Microsoft Graph API.

    Args:
        days: Number of days to look ahead (default: 2 for today and tomorrow)
        mailbox: Optional mailbox to query (default: signed-in user)

    Returns:
        JSON array of calendar events with subject, time, location, etc.
    """
    import json

    try:
        # Calculate time range
        now = datetime.utcnow()
        start_time = now.strftime("%Y-%m-%dT00:00:00Z")
        end_time = (now + timedelta(days=days)).strftime("%Y-%m-%dT23:59:59Z")

        # Build endpoint
        if mailbox:
            endpoint = f"/users/{mailbox}/calendarView"
        else:
            endpoint = "/me/calendarView"

        # Query parameters
        params = {
            "startDateTime": start_time,
            "endDateTime": end_time,
            "$select": "id,subject,start,end,location,isAllDay,isOnlineMeeting,onlineMeeting,organizer,responseStatus,webLink",
            "$orderby": "start/dateTime",
            "$top": 50
        }

        mcp_log(f"[MsGraph] Getting events for next {days} days")

        response = graph_request(endpoint, params=params)

        if "error" in response:
            error = response["error"]
            return f"ERROR: {error.get('message', 'Unknown error')}"

        events = response.get("value", [])

        if not events:
            return json.dumps({"events": [], "message": "Keine Termine gefunden."})

        # Format events
        formatted = [_format_event(e) for e in events]

        return json.dumps({
            "events": formatted,
            "count": len(formatted),
            "range": f"{start_time[:10]} bis {end_time[:10]}"
        }, ensure_ascii=False, indent=2)

    except Exception as e:
        mcp_log(f"[MsGraph] Calendar error: {e}")
        return f"ERROR: {str(e)}"


@mcp.tool()
@require_auth
def graph_get_today_events(mailbox: str = None) -> str:
    """Get today's calendar events via Microsoft Graph API.

    Args:
        mailbox: Optional mailbox to query (default: signed-in user)

    Returns:
        JSON array of today's calendar events
    """
    return graph_get_upcoming_events(days=1, mailbox=mailbox)


# =============================================================================
# Create Event: attendee parsing and duplicate guard (plan-2697 P4)
# =============================================================================

INVITATION_POLICY = "Events with attendees are always sent as invitations."

# calendarView page size for the duplicate check. A page that is not the last one
# (an @odata.nextLink without a match) counts as an incomplete check -> fail closed.
_DUPLICATE_CHECK_PAGE_SIZE = 250


def _extract_address(item) -> str:
    """Return one e-mail address from a string or a Graph-style dict, '' if none."""
    if isinstance(item, dict):
        email = item.get("emailAddress")
        if isinstance(email, dict):
            item = email.get("address", "")
        else:
            item = item.get("address") or item.get("email") or ""
    if not isinstance(item, str):
        return ""
    text = item.strip()
    # "Display Name <addr@host>" -> addr@host
    if "<" in text and text.endswith(">"):
        text = text[text.rfind("<") + 1:-1].strip()
    return text.strip().strip('"').strip("'").strip()


def _parse_attendees(attendees) -> list:
    """Normalize the attendees argument into a list of unique addresses.

    Accepts a single address, a comma- or semicolon-separated string, a JSON list
    string (``'["a@x", "b@y"]'``) or an actual list (strings or Graph dicts).
    Order is kept, duplicates are removed case-insensitively.
    """
    if attendees is None:
        return []

    items = []
    if isinstance(attendees, (list, tuple)):
        items = list(attendees)
    elif isinstance(attendees, str):
        text = attendees.strip()
        parsed = None
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = None
        if isinstance(parsed, list):
            items = parsed
        else:
            if text.startswith("[") and text.endswith("]"):
                text = text[1:-1]
            items = re.split(r"[,;]", text)
    else:
        items = [attendees]

    result = []
    seen = set()
    for item in items:
        address = _extract_address(item)
        if address and address.lower() not in seen:
            seen.add(address.lower())
            result.append(address)
    return result


def _normalize_subject(subject) -> str:
    """Trim, collapse whitespace, compare case-insensitively."""
    return " ".join(str(subject or "").split()).casefold()


def _normalize_start(value) -> str:
    """Normalize a Graph/ISO local date-time to 'YYYY-MM-DDTHH:MM:SS'.

    Graph returns '2026-01-01T10:00:00.0000000'; callers pass '2026-01-01T10:00:00'
    or '2026-01-01T10:00'. Fractional seconds and a trailing 'Z' are dropped.
    """
    text = str(value or "").strip()
    if "." in text:
        text = text.split(".", 1)[0]
    if text.endswith("Z"):
        text = text[:-1]
    try:
        return datetime.fromisoformat(text).replace(tzinfo=None).isoformat(timespec="seconds")
    except ValueError:
        return text


def _event_attendee_set(event: dict) -> set:
    return {
        a.lower()
        for a in (_extract_address(x) for x in (event.get("attendees") or []))
        if a
    }


def _find_duplicate_event(mailbox, subject, start_datetime, end_datetime, attendee_addresses):
    """Look for an existing event with the same subject, start and attendee set.

    Queries calendarView of the same mailbox/calendar the POST goes to, over a window
    of one day around the event (covers any time-zone interpretation of the window).

    Returns the matching Graph event dict or None.
    Raises RuntimeError when the check cannot be completed (caller fails closed).
    """
    start_norm = _normalize_start(start_datetime)
    try:
        start_dt = datetime.fromisoformat(start_norm)
    except ValueError:
        raise RuntimeError(f"start_datetime is not a valid ISO date-time: {start_datetime!r}")
    try:
        end_dt = datetime.fromisoformat(_normalize_start(end_datetime))
    except ValueError:
        end_dt = start_dt
    window_start = start_dt - timedelta(days=1)
    window_end = max(start_dt, end_dt) + timedelta(days=1)

    endpoint = f"/users/{mailbox}/calendarView" if mailbox else "/me/calendarView"
    params = {
        "startDateTime": window_start.isoformat(timespec="seconds"),
        "endDateTime": window_end.isoformat(timespec="seconds"),
        "$select": "id,subject,start,end,attendees,isCancelled,location,isAllDay,"
                   "isOnlineMeeting,onlineMeeting,organizer,responseStatus,webLink",
        "$top": _DUPLICATE_CHECK_PAGE_SIZE,
    }

    response = graph_request(endpoint, params=params)
    if not isinstance(response, dict):
        raise RuntimeError("unexpected calendarView response")
    if "error" in response:
        error = response["error"]
        message = error.get("message", "Unknown error") if isinstance(error, dict) else str(error)
        raise RuntimeError(message)

    wanted_subject = _normalize_subject(subject)
    wanted_attendees = {a.lower() for a in attendee_addresses}
    for event in response.get("value", []) or []:
        if event.get("isCancelled"):
            continue
        if _normalize_subject(event.get("subject")) != wanted_subject:
            continue
        if _normalize_start((event.get("start") or {}).get("dateTime")) != start_norm:
            continue
        if _event_attendee_set(event) != wanted_attendees:
            continue
        return event

    if response.get("@odata.nextLink"):
        raise RuntimeError(
            f"calendarView returned more than {_DUPLICATE_CHECK_PAGE_SIZE} events in the "
            "window; the duplicate check is incomplete")
    return None


@mcp.tool()
@require_auth
def graph_create_calendar_event(
    subject: str,
    start_datetime: str,
    end_datetime: str,
    attendees: str = "",
    body: str = "",
    location: str = "",
    is_online_meeting: bool = True,
    send_invites: bool | None = None,
    mailbox: str = None
) -> str:
    """Create a calendar event (with optional Teams meeting) via Microsoft Graph API.

    Events with attendees are always sent as invitations: Microsoft Graph sends the
    invitation as soon as the event is created. There is no draft mode.

    Duplicate guard: before creating, the tool reads the calendar of the same mailbox
    around the start time. If an event with the same subject (whitespace- and
    case-insensitive), the same start and the same attendee set already exists, nothing
    is created and no invitation is sent; the existing event is returned with
    status "already_exists". If that check fails, nothing is created (fail closed).

    Args:
        subject: Event subject/title
        start_datetime: Start time in ISO format (YYYY-MM-DDTHH:MM:SS), local timezone
        end_datetime: End time in ISO format (YYYY-MM-DDTHH:MM:SS), local timezone
        attendees: Attendee e-mail addresses: one address, comma- or semicolon-separated
                   addresses, or a JSON list string. Every attendee receives an invitation.
        body: Event description/agenda (plain text)
        location: Physical location (ignored for online meetings)
        is_online_meeting: Create as Teams meeting with join link (default: True)
        send_invites: NO EFFECT - accepted only for compatibility with older callers.
                      Events with attendees are always sent as invitations.
        mailbox: Optional mailbox to create event in (default: signed-in user)

    Returns:
        JSON with the event details (Teams link if online meeting), the recipients the
        invitations went to, or the existing event with status "already_exists".
    """
    try:
        # Build endpoint
        if mailbox:
            endpoint = f"/users/{mailbox}/events"
        else:
            endpoint = "/me/events"

        # Parse attendees (string, comma/semicolon list or JSON list string)
        attendee_addresses = _parse_attendees(attendees)
        attendee_list = [
            {"emailAddress": {"address": address}, "type": "required"}
            for address in attendee_addresses
        ]

        # Duplicate guard: fail closed if the check cannot be completed
        try:
            existing = _find_duplicate_event(
                mailbox, subject, start_datetime, end_datetime, attendee_addresses)
        except Exception as e:
            mcp_log(f"[MsGraph] Duplicate check failed, event not created: {e}")
            return (f"ERROR: Duplicate check failed (calendarView query: {e}). "
                    "The event was NOT created and no invitations were sent.")

        if existing is not None:
            result = _format_event(existing)
            existing_recipients = sorted(_event_attendee_set(existing))
            mcp_log(f"[MsGraph] Calendar event already exists, not created again: {subject}")
            output = {
                "success": True,
                "status": "already_exists",
                "message": ("Event already exists (same subject, start and attendees) - "
                            "no new event created, no new invitations sent. "
                            "Termin existiert bereits."),
                "event": result,
                "attendees": existing_recipients,
                "invites_sent": False,
                "invitation_policy": INVITATION_POLICY,
            }
            if result.get("online_url"):
                output["teams_link"] = result["online_url"]
            return json.dumps(output, ensure_ascii=False, indent=2)

        # Build event body
        event_data = {
            "subject": subject,
            "start": {
                "dateTime": start_datetime,
                "timeZone": "Europe/Berlin"
            },
            "end": {
                "dateTime": end_datetime,
                "timeZone": "Europe/Berlin"
            },
            "isOnlineMeeting": is_online_meeting
        }

        # Add optional fields
        if attendee_list:
            event_data["attendees"] = attendee_list

        if body:
            event_data["body"] = {
                "contentType": "text",
                "content": body
            }

        if location and not is_online_meeting:
            event_data["location"] = {"displayName": location}

        if is_online_meeting:
            event_data["onlineMeetingProvider"] = "teamsForBusiness"

        mcp_log(f"[MsGraph] Creating calendar event: {subject} "
                f"(invitations to: {', '.join(attendee_addresses) or 'none'})")

        response = graph_request(endpoint, method="POST", json_body=event_data)

        if "error" in response:
            error = response["error"]
            return f"ERROR: {error.get('message', 'Unknown error')}"

        # Format response
        result = _format_event(response)

        if attendee_addresses:
            tail = (f"{INVITATION_POLICY} Invitations were sent to: "
                    f"{', '.join(attendee_addresses)}.")
        else:
            tail = "No attendees - no invitations sent."
        prefix = ("Teams meeting created."
                  if is_online_meeting and result.get("online_url") else "Event created.")
        message = f"{prefix} {tail}"

        output = {
            "success": True,
            "status": "created",
            "message": message,
            "event": result,
            "invites_sent": bool(attendee_addresses),
            "invitations_sent_to": attendee_addresses,
            "invitation_policy": INVITATION_POLICY,
        }

        if send_invites is False and attendee_addresses:
            output["warning"] = ("send_invites=False has no effect: "
                                 "the invitations were sent anyway.")

        if is_online_meeting and result.get("online_url"):
            output["teams_link"] = result["online_url"]

        return json.dumps(output, ensure_ascii=False, indent=2)

    except Exception as e:
        mcp_log(f"[MsGraph] Create event error: {e}")
        return f"ERROR: {str(e)}"
