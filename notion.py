"""Notion API integration — bidirectional sync with the tasks table."""
import logging
import time
from datetime import date, datetime

import httpx

import config
import db

log = logging.getLogger(__name__)

_BASE = "https://api.notion.com/v1"
_NOTION_VERSION = "2022-06-28"
_PAUSE = 0.35  # seconds between writes; Notion allows about 3 requests per second

# Cached database schema property names (populated lazily on first use).
# Used so we can degrade gracefully when optional properties (Priority,
# Attachment) aren't present in the user's Notion database.
_DB_PROPERTIES_CACHE: set[str] | None = None


def _headers() -> dict:
    return {
        "Authorization": f"Bearer {config.NOTION_API_KEY}",
        "Notion-Version": _NOTION_VERSION,
        "Content-Type": "application/json",
    }


def enabled() -> bool:
    return bool(getattr(config, "NOTION_API_KEY", "") and getattr(config, "NOTION_DATABASE_ID", ""))


def _request(method: str, path: str, body: dict | None = None, *, timeout: float = 10) -> dict:
    """Call the Notion API. Raises httpx.HTTPError on any failure."""
    r = httpx.request(method, f"{_BASE}{path}", headers=_headers(), json=body, timeout=timeout)
    r.raise_for_status()
    return r.json()


def _get_db_properties() -> set[str]:
    """Names of the properties defined on the Notion DB. Only a successful fetch is
    cached; failures raise, so optional properties are never dropped by accident."""
    global _DB_PROPERTIES_CACHE
    if _DB_PROPERTIES_CACHE is None:
        data = _request("GET", f"/databases/{config.NOTION_DATABASE_ID}")
        _DB_PROPERTIES_CACHE = set(data.get("properties", {}))
    return _DB_PROPERTIES_CACHE


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _parse_notion_dt(s: str | None) -> datetime | None:
    """Parse Notion's ISO-8601 UTC timestamp to a naive UTC datetime."""
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _date_str(d) -> str | None:
    if d is None:
        return None
    if isinstance(d, datetime):
        return d.date().isoformat()
    if isinstance(d, date):
        return d.isoformat()
    return str(d)[:10]  # assume ISO string


def _task_to_properties(task: dict) -> dict:
    """Convert a DB task row to Notion page properties."""
    props: dict = {
        "Name": {"title": [{"text": {"content": (task.get("title") or "")[:2000]}}]},
        "Category": {"select": {"name": task.get("category") or "Unknown"}},
        "Done": {"checkbox": bool(task.get("is_done", False))},
    }
    if task.get("id"):
        props["Task ID"] = {"number": int(task["id"])}

    due = _date_str(task.get("due_date"))
    props["Due Date"] = {"date": {"start": due} if due else None}

    done_at = _date_str(task.get("done_at"))
    props["Done At"] = {"date": {"start": done_at} if done_at else None}

    schema = _get_db_properties()
    if "Priority" in schema:
        props["Priority"] = {"checkbox": bool(task.get("is_priority", False))}
    if "Attachment" in schema:
        props["Attachment"] = {"checkbox": int(task.get("attachment_count") or 0) > 0}
    if "Recurrence" in schema:
        rec = task.get("recurrence") or ""
        props["Recurrence"] = {
            "rich_text": [{"text": {"content": rec[:120]}}] if rec else []
        }

    return props


def _extract_page(page: dict) -> dict:
    """Extract relevant fields from a raw Notion page response."""
    props = page.get("properties", {})

    def text(key: str) -> str:
        p = props.get(key, {})
        items = p.get("title") or p.get("rich_text") or []
        return "".join(i.get("plain_text", "") for i in items)

    def select(key: str) -> str | None:
        p = props.get(key, {})
        s = p.get("select")
        return s["name"] if s else None

    def date_prop(key: str) -> str | None:
        p = props.get(key, {})
        d = p.get("date")
        return d["start"] if d else None

    def number(key: str):
        p = props.get(key, {})
        return p.get("number")

    def checkbox(key: str) -> bool:
        p = props.get(key, {})
        return bool(p.get("checkbox", False))

    return {
        "notion_page_id": page["id"],
        "last_edited_time": page.get("last_edited_time", ""),
        "task_id": number("Task ID"),
        "title": text("Name"),
        "category": select("Category"),
        "due_date": date_prop("Due Date"),
        "is_done": checkbox("Done"),
        "is_priority": checkbox("Priority"),
    }


# ---------------------------------------------------------------------------
# DB → Notion
# ---------------------------------------------------------------------------

def _is_permanent(exc: Exception) -> bool:
    """True if Notion rejected this item itself, so sending it again is pointless."""
    return isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (400, 404)


def _find_page(task_id: int) -> str | None:
    """Page already carrying this Task ID, e.g. from a create whose response got lost."""
    data = _request("POST", f"/databases/{config.NOTION_DATABASE_ID}/query", {
        "filter": {"property": "Task ID", "number": {"equals": task_id}},
        "page_size": 1,
    })
    results = data.get("results", [])
    return results[0]["id"] if results else None


def _push_task(task_id: int) -> None:
    """Write the current DB state of a task to its Notion page, creating the page if needed."""
    task = db.get_task(task_id)
    if not task:
        return
    properties = _task_to_properties(task)
    page_id = task.get("notion_page_id") or _find_page(task_id)
    if page_id:
        page = _request("PATCH", f"/pages/{page_id}", {"properties": properties})
    else:
        page = _request("POST", "/pages", {
            "parent": {"database_id": config.NOTION_DATABASE_ID},
            "properties": properties,
        })
    db.set_notion_synced(task_id, page["id"], _parse_notion_dt(page.get("last_edited_time")))
    db.clear_notion_pending(task_id, task["notion_pending"])
    if db.get_task(task_id) is None:  # deleted while we were pushing it
        db.queue_notion_archive(page["id"])


def push_pending() -> tuple[int, int]:
    """Send all queued changes to Notion. Returns (tasks pushed, tasks not pushed).

    Whatever fails because Notion is unavailable stays queued for the next call;
    items Notion rejects are logged and dropped. Only bot.py may call this, one
    call at a time: two parallel pushes could create the same page twice.
    """
    if not enabled():
        return 0, 0
    archives = db.get_notion_archive_queue()
    task_ids = db.get_notion_pending_ids()
    if not archives and not task_ids:
        return 0, 0
    pushed = rejected = 0
    try:
        _get_db_properties()  # fails here, before any item, if Notion is unavailable
        for page_id in archives:
            try:
                _request("PATCH", f"/pages/{page_id}", {"archived": True})
            except httpx.HTTPStatusError as exc:
                if not _is_permanent(exc):
                    raise
                log.warning("Notion refused to archive page %s: %s", page_id, exc)
            db.unqueue_notion_archive(page_id)
            time.sleep(_PAUSE)
        for task_id in task_ids:
            try:
                _push_task(task_id)
                pushed += 1
            except httpx.HTTPStatusError as exc:
                if not _is_permanent(exc):
                    raise
                log.warning("Notion rejected task #%s: %s %s", task_id, exc, exc.response.text[:300])
                task = db.get_task(task_id)
                if task:
                    db.clear_notion_pending(task_id, task["notion_pending"])
                rejected += 1
            time.sleep(_PAUSE)
    except httpx.HTTPError as exc:
        log.warning("Notion push interrupted, will retry: %s: %s", type(exc).__name__, exc)
        return pushed, len(task_ids) - pushed
    return pushed, rejected


# ---------------------------------------------------------------------------
# Notion → DB
# ---------------------------------------------------------------------------

def _query_all_pages() -> list[dict]:
    """Fetch every non-archived page from the linked Notion database."""
    pages: list[dict] = []
    body: dict = {"page_size": 100}
    while True:
        data = _request("POST", f"/databases/{config.NOTION_DATABASE_ID}/query", body, timeout=15)
        pages.extend(data.get("results", []))
        if not (data.get("has_more") and data.get("next_cursor")):
            return pages
        body["start_cursor"] = data["next_cursor"]


def sync_from_notion() -> list[str] | None:
    """
    Pull changes from Notion into MariaDB.

    Strategy:
    - For pages with a Task ID: if Notion's last_edited_time > notion_synced_at,
      apply the Notion data to the DB row. Tasks with changes still queued for
      Notion are skipped: the queued change wins.
    - For pages without a Task ID (created directly in Notion): create a new DB
      task and write the Task ID back to Notion.

    Returns a list of human-readable change descriptions (for logging/alerting),
    or None if Notion couldn't be read.
    """
    if not enabled():
        return []

    try:
        has_priority = "Priority" in _get_db_properties()
        pages = _query_all_pages()
    except httpx.HTTPError as exc:
        log.warning("Notion sync failed: %s: %s", type(exc).__name__, exc)
        return None
    changes: list[str] = []

    for raw_page in pages:
        info = _extract_page(raw_page)
        notion_page_id = info["notion_page_id"]
        last_edited = _parse_notion_dt(info["last_edited_time"])

        # A page we already imported may still lack its Task ID (bot not running, push failed)
        task_id = info.get("task_id") or db.get_task_id_by_notion_page(notion_page_id)

        # ── New page created in Notion (no Task ID) ────────────────────────
        if not task_id:
            title = info["title"].strip()
            if not title:
                continue  # empty page, skip
            category = info["category"] if info["category"] in config.CATEGORIES else "Unknown"
            due_str = info["due_date"]
            due_date: date | None = None
            if due_str:
                try:
                    due_date = date.fromisoformat(due_str[:10])
                except ValueError:
                    pass
            is_priority = bool(info.get("is_priority")) if has_priority else False
            # New tasks are queued for a push, which writes the Task ID back to the page
            new_id = db.add_task(title, title[:500], category, due_date,
                                 is_priority=is_priority, notion_page_id=notion_page_id)
            changes.append(f"Task #{new_id} created from Notion page {notion_page_id[:8]}…")
            log.info("Created task #%s from Notion", new_id)
            continue

        # ── Existing task — check if Notion changed since last sync ────────
        task = db.get_task(task_id)
        if not task:
            log.warning("Notion page references missing task #%s", task_id)
            continue

        if task["notion_pending"]:
            continue  # our own change isn't in Notion yet; the push will overwrite the page

        synced_at: datetime | None = task.get("notion_synced_at")
        if synced_at and last_edited and last_edited <= synced_at:
            continue  # Notion unchanged since our last write

        # Apply Notion changes to DB
        updates: dict = {}

        new_title = (info["title"] or "").strip()[:500]
        if new_title and new_title != task.get("title"):
            updates["title"] = new_title

        new_cat = info["category"]
        if new_cat and new_cat in config.CATEGORIES and new_cat != task.get("category"):
            updates["category"] = new_cat

        due_str = info["due_date"]
        new_due: date | None = None
        if due_str:
            try:
                new_due = date.fromisoformat(due_str[:10])
            except ValueError:
                pass
        if new_due != task.get("due_date"):
            updates["due_date"] = new_due

        if has_priority:
            new_prio = bool(info.get("is_priority"))
            if new_prio != bool(task.get("is_priority")):
                updates["is_priority"] = new_prio

        if updates:
            db.update_task(task_id, from_notion=True, **updates)
            changes.append(f"Task #{task_id} updated from Notion: {sorted(updates)}")
            log.info("Synced task #%s from Notion: %s", task_id, sorted(updates))

        # Handle done status
        if info["is_done"] and not task.get("is_done"):
            db.mark_done(task_id, from_notion=True)
            changes.append(f"Task #{task_id} marked done via Notion")
            log.info("Task #%s marked done from Notion", task_id)

        # Update the sync watermark so we won't re-process this edit
        db.set_notion_synced(task_id, notion_page_id, last_edited)

    return changes
