"""RunFileStaleTest: off Windows, a run file whose pid is alive is still taken over once proven stale (proven_stale):
naming a pid whose process started after the file was last written, another process's pid by then. A true holder,
and one whose start cannot be read, keeps it, and the system's boot decides nothing. The answer is asked once per
record read. The pid's start is faked: no test runs ps."""
import errno
import json
import os
import time
import unittest
from pathlib import Path
from unittest import mock

import support

runfile = support.module("runfile")
update = support.module("update")

HOLDER, OTHER = 4242, 4343  # two pids the alive seam answers for: no process is asked
# The fault read on a Mac on 12-05, as test vectors in seconds since the epoch (UTC): the run file last written 12-04
# 09:04, and the process that had the record's pid after the reboot started 12-05 11:05:12.
WRITTEN, REUSED = 1_796_375_040.0, 1_796_468_712.0
REUSED_PID = 1116
LONG_AGO = 1_000_000_000.0  # a test vector: a write before any boot this system had, 2001-09-09 01:46:40 UTC


def reads(value):
    """A system read faked, so no test runs ps: it answers `value`, or raises it when it is an exception."""
    def reader(*args):
        if isinstance(value, BaseException):
            raise value
        return value
    return reader


def never(*args):
    raise AssertionError("asked")


class RunFileStaleTest(unittest.TestCase):
    def setUp(self):
        tmp = support.temp_dir()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name) / "a config folder"
        self.path = self.folder / runfile.FILE_NAME

    def record(self):
        return json.loads(self.path.read_text(encoding="utf-8"))

    def temps(self):
        return sorted(path.name for path in self.folder.iterdir() if path.name != runfile.FILE_NAME)

    def stale(self, mtime):
        """A run file a holder left, last written at `mtime`."""
        self.folder.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({"pid": HOLDER, "port": 54321}), encoding="utf-8")
        os.utime(self.path, (mtime, mtime))

    def proven_stale(self, started):
        """runfile.proven_stale of HOLDER and the run file, the pid's start faked: `started` an instant or an
        exception the read raises."""
        return runfile.proven_stale(HOLDER, self.path, process_start=reads(started))

    def test_off_windows_a_pid_whose_process_started_after_the_file_was_written_is_not_the_holder(self):
        # Mutation: the pid's start not read. Red: a pid reused since the write holds the file.
        # Mutation: the start compared without the margin. Red: a start read 1 s after the write evicts the file.
        self.stale(WRITTEN)
        for name, started, expected in (("reused after the reboot of the fault", REUSED, True),
                                        ("started a minute after the write", WRITTEN + 60, True),
                                        ("started within the margin after the write", WRITTEN + 1, False)):
            with self.subTest(case=name):
                self.assertIs(self.proven_stale(started), expected)

    def test_off_windows_a_true_holder_started_before_the_file_keeps_it(self):
        # Mutation: the start compare turned around. Red: the holder that wrote the file after its start is evicted.
        self.stale(WRITTEN)
        for name, started in (("a minute before the write", WRITTEN - 60), ("in the second of the write", WRITTEN)):
            with self.subTest(case=name):
                self.assertIs(self.proven_stale(started), False)

    def test_off_windows_a_read_that_fails_keeps_the_holder(self):
        # Mutation: a failed read raised out of the check. Red: the start ends on a traceback instead of today's line.
        # Mutation: a failed read answered as stale. Red: a holder whose start ps cannot tell is evicted.
        # Mutation: a gone file answered as stale. Red: a file another start removed reads as proven stale.
        self.stale(WRITTEN)
        for name, started in (("the start unread", OSError(3, "no such process")),
                              ("the start unparsed", ValueError("no start time"))):
            with self.subTest(case=name):
                try:
                    answer = self.proven_stale(started)
                except (OSError, ValueError) as error:
                    self.fail(f"raised {error!r}")
                self.assertIs(answer, False)
        self.path.unlink()  # the file gone: nothing proves it stale
        self.assertIs(self.proven_stale(REUSED), False)

    def test_off_windows_the_boot_decides_nothing(self):
        # Mutation: the boot read again, a file written before it stale whatever its pid. Red: a holder whose start
        # reads before the write, or cannot be read, is evicted; after a forward clock step that holder is alive, and
        # two copies run. A file written before any boot catches the real boot read too.
        self.stale(LONG_AGO)
        booted = []

        def boot():
            booted.append(True)
            return time.time()

        with mock.patch.object(runfile, "_boot_instant", boot):
            for name, started, expected in (("its start unread", OSError(3, "no such process"), False),
                                            ("its start before the write", LONG_AGO - 60, False),
                                            ("its start after the write", LONG_AGO + 60, True)):
                with self.subTest(case=name):
                    self.assertIs(self.proven_stale(started), expected)
        self.assertEqual(booted, [])

    def test_terminate_reads_a_boot_on_windows_only(self):
        # Mutation: a boot read off Windows. Red on macOS: a newer copy answers not-ours for an older record left
        # before the boot and evicts the file of a holder alive after a forward clock step; it is refused there.
        self.stale(LONG_AGO)
        answer = runfile.terminate(HOLDER, None, self.path, probe=never, end=never)
        if os.name == "nt":
            self.assertEqual(answer, runfile.NOT_OURS)  # written before this boot, as before this change
        else:
            self.assertEqual((answer, answer.error.errno), (runfile.REFUSED, errno.ENOSYS))

    def fault(self):
        """The run file the Mac kept on 12-05: a holder of this version, its pid another process's by then."""
        self.folder.mkdir(parents=True, exist_ok=True)
        record = {"pid": REUSED_PID, "port": 49155, "version": update.RUNNING_VERSION, "secret": "s" * 32,
                  "started": None}
        self.path.write_text(json.dumps(record), encoding="utf-8")
        os.utime(self.path, (WRITTEN, WRITTEN))
        return {**record, "closing": False}

    def checked(self, started, **kwargs):
        """A start whose stale check is runfile.proven_stale with the pid's start faked; every pid alive."""
        def stale(pid, path):
            return runfile.proven_stale(pid, path, process_start=reads(started))

        return runfile.RunFile(self.folder, pid=OTHER, alive=lambda pid: True, stale=stale, **kwargs)

    def test_claim_takes_over_a_file_whose_pid_another_process_has_now(self):
        # Mutation: the claim's live test without the stale check. Red: the start reads the reused pid as its holder
        # and stops, already running, as on the Mac on 12-05.
        for name, started in (("reused after the reboot of the fault", REUSED),
                              ("reused an hour after the write, no reboot", WRITTEN + 3600)):
            with self.subTest(case=name):
                self.fault()
                self.assertIsNone(self.checked(started).claim())
                self.assertEqual((self.record(), self.temps()),
                                 ({"pid": OTHER, "port": None, "version": update.RUNNING_VERSION}, []))

    def test_claim_hands_back_a_true_holder_and_one_whose_start_cannot_be_read(self):
        # Mutation: the stale check's answer ignored, every live file taken over. Red: a running holder's file is
        # removed and two copies run. The second case is the 12-05 file itself: with ps silent it is kept.
        record = self.fault()
        for name, started in (("a true holder", WRITTEN - 60), ("its start unread", OSError(1, "refused"))):
            with self.subTest(case=name):
                self.assertEqual(self.checked(started).claim(), record)
                self.assertEqual((self.record()["pid"], os.stat(self.path).st_mtime), (REUSED_PID, WRITTEN))

    def test_the_wait_for_a_closing_holder_ends_once_its_file_is_proven_stale(self):
        # Mutation: wait_released reads the live pid alone. Red: the wait runs to its bound over a stale file.
        self.fault()
        holder, now = {"pid": REUSED_PID}, [0.0]
        start = self.checked(REUSED, clock=lambda: now[0], sleep=lambda seconds: now.__setitem__(0, now[0] + seconds))
        self.assertEqual((start.wait_released(holder, 15.0), now[0]), (True, 0.0))

    def test_the_default_check_runs_off_windows_only(self):
        # Mutation: the default stale check run on Windows too. Red: on Windows the check is asked, a live pid's file
        # can be taken over there, where terminate tells a reused pid apart.
        # Mutation: no default stale check. Red: off Windows the check is never asked and the file is kept.
        record, asked = self.fault(), []

        def stale(pid, path):
            asked.append((pid, os.fspath(path)))
            return True

        with mock.patch.object(runfile, "proven_stale", stale):
            claimed = runfile.RunFile(self.folder, pid=OTHER, alive=lambda pid: True).claim()
        if os.name == "nt":
            self.assertEqual((claimed, asked), (record, []))
        else:
            self.assertEqual((claimed, asked, self.record()["pid"]),
                             (None, [(REUSED_PID, os.fspath(self.path))], OTHER))

    def counted(self, answers, now):
        """A start on the fake clock `now` whose stale check answers `answers` in turn and counts its asks."""
        asked = []

        def stale(pid, path):
            asked.append(pid)
            return answers[len(asked) - 1]

        start = runfile.RunFile(self.folder, pid=OTHER, alive=lambda pid: True, stale=stale, clock=lambda: now[0],
                                sleep=lambda seconds: now.__setitem__(0, now[0] + seconds))
        return start, asked

    def test_a_wait_over_one_record_asks_the_stale_check_once(self):
        # Mutation: the answer not kept, asked again at each re-read. Red: a wait over a closing true holder asks at
        # every 50 ms step, a ps run each on a Mac.
        self.fault()
        self.path.write_text(json.dumps({**self.record(), "closing": True}), encoding="utf-8")
        now = [0.0]
        start, asked = self.counted([False], now)
        holder = start.claim()
        self.assertEqual((holder["pid"], holder["closing"]), (REUSED_PID, True))
        self.assertEqual((start.wait_released(holder, 15.0), asked), (False, [REUSED_PID]))
        self.assertGreaterEqual(now[0], 15.0)  # it re-read to its bound, about 300 times

    def test_a_record_written_again_is_asked_again(self):
        # Mutation: the answer kept by pid, or one answer for every record. Red: the record the holder wrote since,
        # its pid another process's by then, is still read as that holder's and the wait runs to its bound.
        record = self.fault()
        now = [0.0]
        start, asked = self.counted([False, True], now)
        self.assertEqual(start.claim(), record)
        self.path.write_text(json.dumps({**record, "closing": True}), encoding="utf-8")  # its stop, the same pid
        self.assertEqual((start.wait_released(record, 15.0), asked, now[0]), (True, [REUSED_PID, REUSED_PID], 0.0))

    def test_a_start_time_is_read_from_what_the_system_prints(self):
        # Mutation: each reader's parse. Red: a wrong instant, or a text that names none read as one.
        stat = "1116 (knowledge) agent) S 1 1116 1116 0 -1 4194560 100 0 0 0 1 2 0 0 20 0 1 0 151200 4096 12 0\n"
        for name, read, text, expected in (
                # As ps printed them on a Mac on 12-05 under LC_ALL=C TZ=UTC0, its column's trailing spaces kept.
                ("ps's lstart on a Mac, 12-05 15:40:11 UTC", runfile._lstart, "Sat Dec  5 15:40:11 2026    ",
                 1_796_485_211),
                ("ps's lstart on a Mac, 12-06 02:50:04 UTC", runfile._lstart, "Sun Dec  6 02:50:04 2026",
                 1_796_525_404),
                ("ps's lstart, the test vector of the reused pid", runfile._lstart, "Sat Dec  5 11:05:12 2026\n",
                 REUSED),
                # As Linux printed them in WSL on 12-05: /proc/stat's btime line, /proc/self/stat's first 24 fields.
                ("/proc/stat's btime in WSL", runfile._proc_btime, "btime 1796528286\n", 1_796_528_286),
                ("/proc/stat's btime among other lines", runfile._proc_btime,
                 "cpu  1 2 3 4\nctxt 99\nbtime 1796467200\nprocesses 7\n", 1_796_467_200),
                ("/proc/self/stat's starttime in WSL", runfile._proc_start_ticks,
                 "13 (cat) R 11 11 11 34816 11 4194304 53 0 0 0 0 0 0 0 20 0 1 0 109 1736704 192", 109),
                ("/proc/<pid>/stat's starttime, a name with a parenthesis", runfile._proc_start_ticks, stat, 151200)):
            with self.subTest(read=name):
                self.assertEqual(read(text), expected)
        for name, read, text in (("no btime", runfile._proc_btime, "cpu  1 2 3 4\nctxt 99\n"),
                                 ("a btime that is no number", runfile._proc_btime, "btime soon\n"),
                                 ("nothing", runfile._lstart, ""),
                                 ("a month in another language", runfile._lstart, "sáb dic  5 11:05:12 2026\n"),
                                 ("a day no month has", runfile._lstart, "Sat Dec 41 11:05:12 2026\n"),
                                 ("no seconds", runfile._lstart, "Sat Dec  5 11:05 2026\n"),
                                 ("no name", runfile._proc_start_ticks, "1116 S 1 1116 " + "0 " * 30),
                                 ("cut short", runfile._proc_start_ticks, "1116 (agent) S 1 1116\n")):
            with self.subTest(read=name), self.assertRaises(ValueError):
                read(text)


if __name__ == "__main__":
    unittest.main()
