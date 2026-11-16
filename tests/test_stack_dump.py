"""tests/stack_dump.py: the GIL-safe stand-in for faulthandler_timeout."""

import os
import threading
import unittest

from tests import stack_dump


def _parked_here(ready, release):
    ready.set()
    release.wait(10)


class TestStackDump(unittest.TestCase):
    def _pipe(self):
        r, w = os.pipe()
        self.addCleanup(os.close, r)
        self.addCleanup(os.close, w)
        os.set_blocking(r, False)
        return r, w

    @staticmethod
    def _read(fd):
        out = b""
        while True:
            try:
                chunk = os.read(fd, 65536)
            except BlockingIOError:
                break
            if not chunk:
                break
            out += chunk
        return out.decode()

    def test_dumps_every_other_thread_once_the_timeout_passes(self):
        r, w = self._pipe()
        ready, release = threading.Event(), threading.Event()
        parked = threading.Thread(
            target=_parked_here, args=(ready, release), name="parked-thread"
        )
        parked.start()
        self.addCleanup(parked.join)
        self.addCleanup(release.set)
        self.assertTrue(ready.wait(10))

        dumper = threading.Thread(
            target=stack_dump.dump_after,
            args=(0.01, threading.Event(), w, "tests/x.py::test_slow"),
            name="dumper-under-test",
        )
        dumper.start()
        dumper.join(10)

        out = self._read(r)
        self.assertIn("Still running after 0:00:00: tests/x.py::test_slow", out)
        self.assertIn("(parked-thread)", out)
        self.assertIn("in _parked_here", out)
        # This thread, blocked in dumper.join() while the dump ran.
        self.assertIn("in test_dumps_every_other_thread_once_the_timeout_passes", out)
        # But not the thread doing the dumping. (Matched by name, not by
        # "in dump_after": with stack_dump_timeout set, this test's own timer
        # thread is parked in dump_after too, and is rightly in the dump.)
        self.assertNotIn("(dumper-under-test)", out)

    def test_silent_when_the_test_finishes_first(self):
        r, w = self._pipe()
        done = threading.Event()
        done.set()
        stack_dump.dump_after(5, done, w, "tests/x.py::test_fast")
        self.assertEqual(self._read(r), "")
