"""
Per-minute cron job: fire any reminders whose remind_at has passed.

Cron entry:
  * * * * * /usr/bin/python3.11 /home/YOU/todobot/reminder_check.py >> /var/log/todobot_reminders.log 2>&1
"""
import db
from formatting import CATEGORY_EMOJI, fmt_date
from telegram_send import send


def _reminder_keyboard(task_id: int) -> dict:
    """Keyboard rendered as raw JSON for the Telegram HTTP API
    (we don't have a python-telegram-bot Application context here)."""
    return {
        "inline_keyboard": [
            [
                {"text": "✅ Done", "callback_data": f"act:{task_id}:done"},
                {"text": "💤 Snooze 1h", "callback_data": f"act:{task_id}:snz1h"},
                {"text": "🌅 Tomorrow AM", "callback_data": f"act:{task_id}:snzAM"},
            ]
        ]
    }


def _format_reminder(task: dict) -> str:
    emoji = CATEGORY_EMOJI.get(task["category"], "📌")
    lines = [
        f"⏰ Reminder (#{task['id']}):",
        f"📌 {task['title']}",
        f"{emoji} {task['category']}",
    ]
    if task.get("is_priority"):
        lines.append("⭐ priority")
    if task.get("due_date"):
        lines.append(f"📅 {fmt_date(task['due_date'])}")
    return "\n".join(lines)


def main() -> None:
    pending = db.get_due_reminders()
    if not pending:
        return
    for task in pending:
        try:
            # No retries here: the next run is a minute away, and overlapping
            # runs would send the reminder twice.
            send(_format_reminder(task), reply_markup=_reminder_keyboard(task["id"]), retry=False)
            db.mark_reminder_sent(task["id"])
        except Exception as exc:  # noqa: BLE001
            # Don't mark sent if delivery failed — try again next minute.
            print(f"reminder_check: failed to send #{task['id']}: {exc}")


if __name__ == "__main__":
    main()
