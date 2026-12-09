"""How a SkillSession is described to the people in it.

Two things every session list needs and used to get wrong:

* `joinable(session)` — whether "Join" should be offered NOW. Lists used to
  send `joinable = status == confirmed`, so a session days away showed a Join
  button that the join endpoint then refused. This is the same window
  `livekit_views.JoinSessionView` enforces, from one pair of constants.

* `session_topic(note)` — a title for the row. `SkillSession.note` is built at
  booking time as "Topic: X. Requested slot: Mon 23 · 6 PM." (skills/views.py
  `_extract_note`), and the slot part goes stale the moment the session is
  moved — the row then read "Requested slot: Sat 12" beside a Friday time.
  The time is always shown on its own, so the slot text is dropped here, at
  display, which also fixes rows moved before this existed.
"""
import re
from datetime import timedelta

from django.utils import timezone

# Join from 15 minutes before the start until 2 hours after the end.
SKILL_JOIN_LEAD = timedelta(minutes=15)
SKILL_JOIN_GRACE = timedelta(hours=2)

_SLOT_TEXT = re.compile(r"\s*Requested(?: slot)?:\s*[^.]*\.?", re.IGNORECASE)
_TOPIC_PREFIX = re.compile(r"^\s*Topic:\s*", re.IGNORECASE)


def joinable(session, now=None):
    if session.status != "confirmed":
        return False
    if session.started_at:
        return True
    if not session.scheduled_for:
        return False
    now = now or timezone.now()
    ends_at = session.scheduled_for + timedelta(minutes=session.duration_mins or 0)
    return session.scheduled_for - SKILL_JOIN_LEAD <= now <= ends_at + SKILL_JOIN_GRACE


def session_topic(note, default="1-on-1 session", limit=80):
    text = _SLOT_TEXT.sub(" ", note or "")
    text = re.sub(r"\s+", " ", _TOPIC_PREFIX.sub("", text)).strip()
    # "Topic: Guitar basics." -> "Guitar basics" (keep a sentence's own full stop otherwise)
    if text.endswith(".") and text.count(".") == 1:
        text = text[:-1].strip()
    return (text[:limit] or default)
