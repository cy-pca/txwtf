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

    @staticmethod
    def _drain(fd):
        """Read ``fd`` to EOF in a thread. Returns the thread and the list its
        chunks are appended to.

        The dump has to be read while it is written. An xdist worker's dump of
        every thread can be larger than the pipe's buffer (64 KiB on Linux),
        and then ``dump_after`` blocks in ``os.write`` until someone reads:
        reading only after it finished hung it (cy-pca/txwtf#11's Unit Tests,
        "dump_after did not finish in 30s"), and reading only what was already
        there returned a dump cut off mid-line (master run 44899066504).
        """
        chunks = []

        def read():
            while chunk := os.read(fd, 65536):
                chunks.append(chunk)

        reader = threading.Thread(target=read, name="dump-reader", daemon=True)
        reader.start()
        return reader, chunks

    def test_dumps_every_other_thread_once_the_timeout_passes(self):
        r, w = os.pipe()
        self.addCleanup(os.close, r)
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
        reader, chunks = self._drain(r)
        dumper.start()
        dumper.join(30)
        self.assertFalse(dumper.is_alive(), "dump_after did not finish in 30s")
        os.close(w)  # EOF for the reader
        reader.join(10)
        self.assertFalse(reader.is_alive(), "the dump's reader did not reach EOF")
        out = b"".join(chunks).decode()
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
