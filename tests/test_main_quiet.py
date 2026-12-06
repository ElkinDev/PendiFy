"""QuietStartTest: --quiet, a start by the system at logon, on the seams of MainCommandTest.

A quiet start never calls the opener and shows no message box for a start that ends well (already running, the
page not known yet); a start that fails still shows its line. Without the flag both behave as before.
"""
import json
import os
import threading
import sys
import unittest
from unittest import mock

import support
import test_main as main_test

config = support.module("config")
entry = support.module("__main__")
runfile = support.module("runfile")
update = support.module("update")

PAGE_LINE = r"^page: http://127\.0\.0\.1:\d+/\n$"
WORKER = "http://127.0.0.1:9"


class QuietStartTest(unittest.TestCase):
    setUp = main_test.MainCommandTest.setUp
    run_main = main_test.MainCommandTest.run_main

    def started(self, *flags, opened, console=False, **kwargs):
        stop = threading.Event()
        stop.set()  # one tick: the start goes through the opener's place and ends
        return self.run_main("--data-dir", str(self.data), "--worker", WORKER, *flags, stop=stop,
                             opener=lambda url: opened.append(url) or True, console=lambda: console, **kwargs)

    def test_a_quiet_start_with_no_pair_opens_nothing_and_still_prints_the_page_line(self):
        # Mutation: the opener's place at the page left as it was. Red: the browser is opened at logon.
        opened = []
        code, out, err = self.started("--quiet", opened=opened)
        self.assertEqual((code, err, opened, self.boxes), (0, "", [], []))
        self.assertRegex(out, PAGE_LINE)
        self.assertTrue(self.store.read().secret)  # the pairing page served as ever, its pair made
        code, out, err = self.started(opened=opened)  # without the flag, as today: the page opens
        self.assertEqual((code, err, len(opened), self.boxes), (0, "", 1, []))
        self.assertEqual(out, f"page: {opened[0]}\n")

    def holder(self, port):
        self.run_file.parent.mkdir(parents=True, exist_ok=True)
        # A running copy of this version: a second start opens its page, never replaces it.
        record = {"pid": os.getppid(), "port": port, "version": update.RUNNING_VERSION}
        self.run_file.write_text(json.dumps(record), encoding="utf-8")

    def test_a_quiet_start_against_a_running_instance_opens_nothing_shows_no_box_and_exits_0(self):
        # Mutation: the opener's place at a second start left as it was. Red: the running page is opened.
        # Mutation: the box shown for a quiet start that ends well. Red: a message box at logon.
        # Mutation: the quiet start says the opening line. Red: "opening the page" printed while nothing opens.
        self.holder(54321)
        opened = []
        self.assertEqual(self.started("--quiet", opened=opened), (0, "already running\n", ""))
        self.assertEqual((opened, self.boxes), ([], []))
        self.assertEqual(self.started(opened=opened), (0, entry.ALREADY_RUNNING_LINE + "\n", ""))
        self.assertEqual((opened, self.boxes), (["http://127.0.0.1:54321/"], [entry.ALREADY_RUNNING_LINE]))

    @unittest.skipUnless(sys.platform == "win32", "Windows only: the winner's open handle holds the run file only where an open file is locked")
    def test_a_quiet_start_whose_running_page_is_not_known_shows_no_box_and_exits_0(self):
        # Mutation: the box shown for the page not known yet. Red: a message box at logon.
        # Mutation: the quiet start says the page-not-known line. Red: a page promised that it will never open.
        self.run_file.parent.mkdir(parents=True)
        for flags, line, shown in ((("--quiet",), "already running", []),
                                   ((), entry.PAGE_NOT_KNOWN_LINE, [entry.PAGE_NOT_KNOWN_LINE])):
            with self.subTest(flags=flags):
                del self.boxes[:]
                with open(self.run_file, "w", encoding="utf-8") as held:  # the winner's handle, no port ever

                    def write(held=held):
                        held.seek(0)
                        held.truncate()
                        json.dump({"pid": os.getppid(), "port": None, "version": update.RUNNING_VERSION}, held)
                        held.flush()

                    clock, opened = main_test.FakeClock(write), []
                    result = self.started(*flags, opened=opened, clock=clock.clock, sleep=clock.sleep)
                self.assertEqual((result, opened, self.boxes), ((0, line + "\n", ""), [], shown))

    def test_a_quiet_start_over_a_run_file_left_before_the_boot_serves_its_page(self):
        # Mutation: the claim's live test without the stale check. Red: "already running", as the LaunchAgent's
        # start printed at every login on the Mac on 12-05, its run file's pid another process's after the reboot.
        self.run_file.parent.mkdir(parents=True, exist_ok=True)
        record = {"pid": os.getppid(), "port": 49155, "version": update.RUNNING_VERSION, "secret": "s" * 32,
                  "started": None}  # alive, as the pid that knowledge-agent had by then
        self.run_file.write_text(json.dumps(record), encoding="utf-8")
        written = os.stat(self.run_file).st_mtime - 86_400  # last written a day ago
        os.utime(self.run_file, (written, written))
        booted, asked, real = written + 3_600, [], runfile.RunFile  # the reboot an hour after the write

        def checked(folder, **seams):  # this start's run file with the pid's start faked: a minute after the reboot
            def stale(pid, path):
                asked.append(pid)
                return runfile.proven_stale(pid, path, process_start=lambda pid: booted + 60)
            return real(folder, stale=stale, **seams)

        opened = []
        with mock.patch.object(runfile, "RunFile", checked):
            code, out, err = self.started("--quiet", opened=opened)
        self.assertRegex(out, PAGE_LINE)  # served, never "already running"
        self.assertEqual((code, err, opened, self.boxes, asked), (0, "", [], [], [os.getppid()]))
        self.assertFalse(self.run_file.exists())  # its own record, released at its stop

    def test_a_quiet_start_that_fails_still_shows_its_line(self):
        # Mutation: every box silenced under --quiet. Red: a failed start at logon says nothing.
        self.run_file.parent.mkdir(parents=True)
        self.run_file.mkdir()  # a folder in the run file's place: no start can claim it
        line = entry.CLAIM_FAILED_LINE.format(path=self.run_file)
        opened = []
        self.assertEqual(self.started("--quiet", opened=opened), (1, line + "\n", ""))
        self.assertEqual((opened, self.boxes), ([], [line]))
        self.run_file.rmdir()
        self.store.path.mkdir()  # a folder in the config file's place: it can be neither read nor written
        line = config.UNAVAILABLE.format(path=self.store.path)
        del self.boxes[:]
        self.assertEqual(self.started("--quiet", opened=opened), (1, line + "\n", ""))
        self.assertEqual((opened, self.boxes), ([], [line]))


if __name__ == "__main__":
    unittest.main()
