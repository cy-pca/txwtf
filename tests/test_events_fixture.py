"""
The backend's event contract for the web app, tests/fixtures/events.json.

cy-pca/txwtf-spa's jest tests check that the web app subscribes to the channels
and listens for the event types the backend publishes. They read a copy of this
fixture (its frontend/fixtures/events.json) rather than txwtf/core/events.py
(docs/roadmap/SPA_SPLIT.md). This test keeps the fixture in step with events.py:
it fails when events.py changes and the fixture doesn't. Copy a changed fixture
to txwtf-spa.

To regenerate it after changing events.py:

    TXWTF_UPDATE_FIXTURES=1 pytest tests/test_events_fixture.py
"""

import json
import os
import unittest
from pathlib import Path
from unittest import mock

from txwtf.core import events

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "events.json"

# Stand-in ids, swapped back for the placeholders in the exported channel names.
_USER_ID = 424242
_GROUP_ID = 434343


async def _channels():
    """The channel each emit_* helper publishes on, with {placeholders} for its ids."""
    sent = []

    async def capture(event):
        sent.append(event.channel)

    helpers = {
        "user": lambda: events.emit_user_event(
            events.EventType.USER_UPDATED, _USER_ID, {}
        ),
        "user_status": lambda: events.emit_user_status_event(
            _USER_ID, "someone", "offline", "online"
        ),
        "call": lambda: events.emit_call_event(
            events.EventType.CALL_RINGING, _USER_ID, {}
        ),
        "bank": lambda: events.emit_bank_event(
            events.EventType.BANK_BALANCE_CHANGED, _USER_ID, {}
        ),
        "group": lambda: events.emit_group_event(
            events.EventType.GROUP_CREATED, _GROUP_ID, {}
        ),
        "loan": lambda: events.emit_loan_event(
            events.EventType.LOAN_OFFER_CREATED, _USER_ID, {}
        ),
    }
    channels = {}
    with mock.patch.object(events, "emit_event", capture):
        for name, emit in helpers.items():
            sent.clear()
            await emit()
            channels[name] = (
                sent[0]
                .replace(str(_USER_ID), "{user_id}")
                .replace(str(_GROUP_ID), "{group_id}")
            )
    return channels


async def build_fixture():
    return {
        "_generated_by": "tests/test_events_fixture.py; regenerate with "
        "TXWTF_UPDATE_FIXTURES=1",
        "event_types": {member.name: member.value for member in events.EventType},
        "channels": await _channels(),
    }


class TestEventsFixture(unittest.IsolatedAsyncioTestCase):
    async def test_fixture_matches_events_py(self):
        expected = await build_fixture()
        text = json.dumps(expected, indent=2, sort_keys=True) + "\n"
        if os.environ.get("TXWTF_UPDATE_FIXTURES") == "1":
            FIXTURE.parent.mkdir(parents=True, exist_ok=True)
            FIXTURE.write_text(text, encoding="utf-8")
        self.assertTrue(FIXTURE.is_file(), f"{FIXTURE} is missing")
        self.assertEqual(
            json.loads(FIXTURE.read_text(encoding="utf-8")),
            expected,
            "tests/fixtures/events.json is out of date; regenerate it with "
            "TXWTF_UPDATE_FIXTURES=1 pytest tests/test_events_fixture.py",
        )
