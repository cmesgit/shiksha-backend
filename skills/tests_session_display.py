"""skills/session_display.py — Join only near the start; titles without stale slot text."""
import datetime

from django.test import SimpleTestCase
from django.utils import timezone

from .session_display import joinable, session_topic


class _S:
    def __init__(self, starts_in, status="confirmed", started_at=None, duration_mins=60):
        self.status = status
        self.started_at = started_at
        self.duration_mins = duration_mins
        self.scheduled_for = timezone.now() + starts_in


class JoinableTests(SimpleTestCase):
    def test_days_ahead_is_not_joinable(self):
        self.assertFalse(joinable(_S(datetime.timedelta(days=2))))

    def test_fifteen_minutes_before_is_joinable(self):
        self.assertTrue(joinable(_S(datetime.timedelta(minutes=14))))
        self.assertFalse(joinable(_S(datetime.timedelta(minutes=16))))

    def test_long_after_the_end_is_not_joinable(self):
        self.assertTrue(joinable(_S(-datetime.timedelta(hours=2))))
        self.assertFalse(joinable(_S(-datetime.timedelta(hours=3, minutes=1))))

    def test_started_or_unconfirmed(self):
        self.assertTrue(joinable(_S(datetime.timedelta(days=2), started_at=timezone.now())))
        self.assertFalse(joinable(_S(datetime.timedelta(minutes=5), status="requested")))


class TopicTests(SimpleTestCase):
    def test_slot_text_is_dropped(self):
        self.assertEqual(session_topic("Topic: Barre chords. Requested slot: Sat 12 Dec · 9 AM."), "Barre chords")
        self.assertEqual(session_topic("Requested slot: Sat 12 Dec · 9 AM."), "1-on-1 session")
        self.assertEqual(session_topic("Requested: 2026-12-12 · 9 AM."), "1-on-1 session")

    def test_free_text_is_kept(self):
        self.assertEqual(session_topic("I want help with scales. Mostly major ones."),
                         "I want help with scales. Mostly major ones.")
        self.assertEqual(session_topic("Topic: Python. Requested slot: Mon 14 · 9 AM. Duration: 90 min."),
                         "Python. Duration: 90 min.")
        self.assertEqual(session_topic("", default="Session"), "Session")
