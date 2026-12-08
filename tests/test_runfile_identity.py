"""HolderIdentityTest: a run file names its holder only while the pid's process is the PendiFy that wrote it
(runfile.is_holder): a pid the system handed to another program after a reboot, a dead pid, a live real instance, a
file older than the boot, the page's proof of the secret, and the command-line reads of Windows and macOS on faked
system answers, then on the real system where the test runs."""
import http.client
import http.server
import json
import os
import struct
import subprocess
import sys
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

import support

config = support.module("config")
page = support.module("page")
pairing = support.module("pairing")
runfile = support.module("runfile")
worker = support.module("worker")

HOLDER, OTHER = 4242, 4343  # pids the seams answer for: no process is asked
PORT = 49155
SECRET = "0123456789abcdef" * 2  # a test vector, never a run file's
EPOCH = 11_644_473_600  # seconds from 1601 to 1970
BOOT = 1_796_747_005.257771  # a test vector: kern.boottime of the Mac on 12-08, 11:23:25
STARTED = (int(BOOT) + 60 + EPOCH) * 10**7  # a holder started a minute after that boot, as FILETIME counts it
BEFORE_BOOT = BOOT - 26 * 3600  # the 12-07 09:07 write of the run file the 12-08 boot left behind
AFTER_BOOT = BOOT + 600
PENDIFY = "/opt/homebrew/Cellar/python@3.12/3.12.16/Frameworks/Python.framework/Versions/3.12/Resources/Python.app/" \
          "Contents/MacOS/Python -m pendify --quiet"
SPEECH = "/System/Library/Frameworks/ApplicationServices.framework/Versions/A/Frameworks/SpeechSynthesis.framework/" \
         "Versions/A/XPCServices/SpeechSynthesisServerXPC.xpc/Contents/MacOS/SpeechSynthesisServerXPC"
REAL = os.name == "nt" or sys.platform == "darwin"  # the two systems PendiFy reads a process on


def never(*args):
    raise AssertionError(f"asked: {args}")


def refused(*args):
    raise PermissionError(1, "the system refused the read", str(args))


class HolderIdentityTest(unittest.TestCase):
    def setUp(self):
        tmp = support.temp_dir()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name) / "a config folder"
        self.folder.mkdir()
        self.path = self.folder / runfile.FILE_NAME

    def write(self, mtime=AFTER_BOOT, **fields):
        record = {"pid": HOLDER, "port": PORT, "version": "0.1.15", "secret": SECRET, "started": None, **fields}
        self.path.write_text(json.dumps(record), encoding="utf-8")
        os.utime(self.path, (mtime, mtime))
        return record

    def start(self, command=lambda pid: PENDIFY, process_start=lambda pid: STARTED, boot=lambda: BOOT,
              ask=lambda port, secret: runfile.UNKNOWN, alive=lambda pid: True):
        """A start of OTHER whose identity reads are the seams given: by default a live pid running pendify, started
        when the record says, after the boot, its page an older copy's."""
        return runfile.RunFile(self.folder, pid=OTHER, alive=alive, identify=lambda record: runfile.is_holder(
            record, self.path, command=command, process_start=process_start, boot_instant=boot, ask=ask))

    def taken_over(self, start):
        self.assertIsNone(start.claim())
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["pid"], OTHER)

    def test_a_pid_another_program_has_now_is_stale_and_taken_over(self):
        # Mutation: the command line not read (a live pid is the holder, as in 0.1.15). Red: the 12-08 record, its pid
        # 1075 SpeechSynthesisServerXPC's, is handed back and the start ends on "already running".
        # Mutation: the creation time not compared. Red: a pendify line started at another time keeps the file.
        for name, fields, command, created in (("another program", {}, SPEECH, STARTED),
                                               ("another pendify process", {"started": STARTED}, PENDIFY, STARTED + 1)):
            with self.subTest(pid=name):
                self.write(**fields)
                self.taken_over(self.start(command=lambda pid, line=command: line,
                                           process_start=lambda pid, created=created: created))

    def test_a_dead_pid_is_taken_over_and_never_asked_who_it_is(self):
        # Mutation: the identity asked before the pid's life. Red: a read of a pid that names no process.
        self.write(started=STARTED)
        self.taken_over(self.start(command=never, process_start=never, boot=never, ask=never, alive=lambda pid: False))

    def test_a_live_instance_keeps_the_file(self):
        # Mutation: a holder whose reads all agree taken over. Red: a second copy runs beside the first.
        # Mutation: an unknown page answer read as a refusal. Red: a running 0.1.15 copy, with no proof route, loses it.
        for name, fields, answer in (("its time and its page agree", {"started": STARTED}, runfile.PROVEN),
                                     ("an older copy's page", {"started": STARTED}, runfile.UNKNOWN),
                                     ("no time, written after the boot", {}, runfile.UNKNOWN),
                                     ("closing, its page not asked", {"started": STARTED, "closing": True}, None)):
            with self.subTest(holder=name):
                record = self.write(**fields)
                ask = never if answer is None else lambda port, secret, answer=answer: answer
                holder = self.start(ask=ask).claim()
                self.assertEqual((holder["pid"], holder["started"]), (HOLDER, record["started"]))
                self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), record)  # untouched

    def test_a_page_that_refutes_the_secret_makes_the_file_stale(self):
        # Mutation: the page's answer not read. Red: a port another program serves now keeps a pendify pid's file.
        self.write(started=STARTED)
        asked = []
        self.taken_over(self.start(ask=lambda port, secret: asked.append((port, secret)) or runfile.REFUTED))
        self.assertEqual(asked, [(PORT, SECRET)])

    def test_a_file_older_than_the_boot_is_stale_even_when_its_pid_runs_pendify(self):
        # Mutation: no boot test. Red: after a reboot a pendify start given the old pid keeps the old file.
        # Mutation: the boot test reads the file's write when the record has a start time. Red: the second case.
        for name, mtime, fields, created in (("no time, written before the boot", BEFORE_BOOT, {}, None),
                                             ("started before the boot, time unread", AFTER_BOOT,
                                              {"started": (int(BEFORE_BOOT) + EPOCH) * 10**7}, OSError)):
            with self.subTest(record=name):
                self.write(mtime=mtime, **fields)

                def process_start(pid, created=created):
                    if created is OSError:
                        raise PermissionError(1, "refused", str(pid))
                    return never(pid)

                self.taken_over(self.start(process_start=process_start))

    def test_a_holder_its_creation_time_proves_is_kept_whatever_the_boot_reads(self):
        # Mutation: the boot test asked once the creation time proved the pid. Red: a clock set forward after login
        # moves kern.boottime past the holder's start and a second copy takes its file.
        self.write(mtime=BEFORE_BOOT, started=STARTED)
        self.assertEqual(self.start(boot=lambda: STARTED / 10**7 - EPOCH + 3600).claim()["pid"], HOLDER)

    def test_reads_that_cannot_decide(self):
        # Mutation: a refused command-line read taken as pendify. Red: another user's process, or one gone, holds it.
        # Mutation: a failed start or boot read taken as stale. Red: a live holder loses its file to a read error.
        # Mutation: no reader on this system read as not pendify. Red: every holder lost where nothing can be read.
        self.write(started=STARTED)
        self.taken_over(self.start(command=refused))
        self.write(started=STARTED)
        self.assertEqual(self.start(process_start=refused, boot=refused).claim()["pid"], HOLDER)
        # Mutation: an unread start time on a record with no time taken as stale. Red: a 0.1.15 holder whose start
        # the system refuses to read loses its file.
        self.write()  # no time recorded: the boot and the pid's start are asked, and neither can be read
        self.assertEqual(self.start(command=lambda pid: None, process_start=refused, boot=refused).claim()["pid"],
                         HOLDER)

    def test_a_record_with_no_time_is_stale_once_its_pid_started_after_the_write(self):
        # Mutation: no start test on a record with no time. Red: a start killed between its claim and its publish,
        # no reboot since, whose pid went to a pip update run from PendiFy's own venv, blocks every start.
        # Mutation: no margin on that test. Red: the true holder, its start read a second after its own write, loses
        # its file.
        written = AFTER_BOOT
        venv_pip = "/Users/someone/Library/Application Support/pendify/venv/bin/python -m pip install -U pendify"
        for name, created, kept in (("a venv pip process, started after the write", written + 30, False),
                                    ("the holder, its start read within the margin", written + 1, True)):
            with self.subTest(pid=name):
                record = self.write(mtime=written, port=None, secret=None, version="0.1.15")
                start = self.start(command=lambda pid: venv_pip, ask=never,
                                   process_start=lambda pid, created=created: (int(created) + EPOCH) * 10**7)
                if kept:
                    self.assertEqual(start.claim()["pid"], HOLDER)
                    self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), record)
                else:
                    self.taken_over(start)

    def test_the_claim_writes_its_start_time(self):
        # Mutation: the claim writes {pid, port, version} as 0.1.15 did. Red: a claim left by a killed start is told
        # by no creation time.
        start = runfile.RunFile(self.folder, pid=OTHER, alive=lambda pid: True)
        with mock.patch.object(runfile, "process_started", lambda: STARTED):
            self.assertIsNone(start.claim())
            self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["started"], STARTED)
        start.publish(PORT)  # the publish keeps the claim's time, never read again
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["started"], STARTED)

    def test_a_stale_verdict_is_asked_once_and_a_live_one_at_each_read(self):
        # Mutation: no verdict kept. Red: a 15 s wait re-reading a stale record asks the system every 50 ms.
        # Mutation: the live verdict kept too. Red: a closing holder's pid that goes to another program within the
        # wait still reads as the holder, and that start ends on "page not known".
        self.write(started=STARTED, closing=True)
        asked, verdict = [], {"live": True}
        start = runfile.RunFile(self.folder, pid=OTHER, alive=lambda pid: True,
                                identify=lambda record: asked.append(record["pid"]) or verdict["live"])
        holder = start.claim()
        self.assertEqual(holder["pid"], HOLDER)
        self.assertFalse(start.wait_released(holder, 0))
        self.assertEqual(asked, [HOLDER, HOLDER])  # asked again: the holder may be gone by now
        verdict["live"] = False  # its pid went to another program
        self.assertTrue(start.wait_released(holder, 0))
        self.assertTrue(start.wait_released(holder, 0))
        self.assertEqual(asked, [HOLDER, HOLDER, HOLDER])  # the stale verdict kept, never asked again


class SystemReadTest(unittest.TestCase):
    """The reads on faked system answers, then the real ones of this system."""

    def fake_system(self, name, platform):
        fake_os = types.SimpleNamespace(name=name, getpid=os.getpid, strerror=os.strerror, stat=os.stat)
        return mock.patch.multiple(runfile, os=fake_os, sys=types.SimpleNamespace(platform=platform))

    def test_the_mac_reads_parse_what_sysctl_answers(self):
        # Mutation: argc not read (the environment joined in). Red: PATH= in the line.
        # Mutation: the padding after the executable's path kept. Red: the line opens on blanks.
        # Mutation: usec dropped, or seconds read as FILETIME ticks. Red: the start time and the boot.
        argv = [b"/opt/homebrew/bin/python3.12", b"-m", b"pendify", b"--quiet"]
        answers = {(1, 8): struct.pack("=i", 1_048_576),
                   (1, 49, HOLDER): struct.pack("=i", 4) + b"/opt/homebrew/bin/python3.12\0\0\0\0" + b"\0".join(argv)
                   + b"\0PATH=/usr/bin\0PENDIFY_APP=/Applications/PendiFy.app\0",
                   (1, 14, 1, HOLDER): struct.pack("=qi", 1_796_747_065, 250_000) + bytes(636),
                   (1, 14, 1, OTHER): b"",
                   (1, 21): struct.pack("=qi", 1_796_747_005, 257_771) + bytes(4),
                   (1, 49, OTHER): struct.pack("=i", 3) + b"/bin/sh\0\0sh\0"}  # cut short: one argument of three

        def sysctl(names, size):
            if tuple(names) not in answers:
                raise OSError(22, "Invalid argument")
            return answers[tuple(names)][:size]

        with self.fake_system("posix", "darwin"), mock.patch.object(runfile, "_sysctl", sysctl):
            self.assertEqual(runfile.command_line(HOLDER), "/opt/homebrew/bin/python3.12 -m pendify --quiet")
            self.assertEqual(runfile._process_start(HOLDER), (1_796_747_065 + EPOCH) * 10**7 + 2_500_000)
            self.assertAlmostEqual(runfile._boot_instant(), 1_796_747_005.257771, places=5)
            with self.assertRaises(ProcessLookupError):
                runfile._process_start(OTHER)
            with self.assertRaises(OSError):
                runfile.command_line(OTHER)
            with self.assertRaises(OSError):
                runfile.command_line(1)  # another user's process: sysctl refuses with EINVAL

    def test_the_windows_read_answers_the_command_line_or_the_refusal(self):
        # Mutation: a refused read answered as an empty line. Red: is_holder sees no refusal.
        lines = {HOLDER: r'"C:\Python312\pythonw.exe" -m pendify --quiet'}

        def windows(pid):
            if pid not in lines:
                raise PermissionError(13, "Access is denied", str(pid))
            return lines[pid]

        with self.fake_system("nt", "win32"), mock.patch.object(runfile, "_windows_command_line", windows):
            self.assertEqual(runfile.command_line(HOLDER), lines[HOLDER])
            with self.assertRaises(PermissionError):
                runfile.command_line(OTHER)
        with self.fake_system("posix", "linux"):
            self.assertIsNone(runfile.command_line(HOLDER))  # no reader: nothing decided
            self.assertIsNone(runfile._process_start(HOLDER))

    def child(self, *arguments):
        process = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()", *arguments],
                                   stdin=subprocess.PIPE)
        self.addCleanup(process.wait, 30)
        self.addCleanup(process.stdin.close)  # it ends by itself once its input closes: no process is ended
        return process

    @unittest.skipUnless(REAL, "the command line and the creation time are read only on Windows and macOS")
    def test_the_real_reads_tell_a_live_pendify_from_another_program(self):
        # Mutation: a real read that answers nothing. Red: a live program not PendiFy keeps the file on this system.
        if runfile.PROGRAM in sys.executable:
            self.skipTest("this interpreter's own path names the package")
        tmp = support.temp_dir()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / runfile.FILE_NAME
        path.write_text("{}", encoding="utf-8")  # written now: after the boot
        ours, other = self.child(runfile.PROGRAM), self.child()
        for process, expected in ((ours, True), (other, False)):
            with self.subTest(holder=expected):
                self.assertEqual(runfile.PROGRAM in runfile.command_line(process.pid), expected)
                record = {"pid": process.pid, "port": None, "closing": False, "version": None, "secret": None,
                          "started": runfile._process_start(process.pid)}
                self.assertEqual(runfile.is_holder(record, path), expected)
                self.assertFalse(runfile.is_holder({**record, "started": record["started"] + 10**7}, path))
        own = runfile.process_started()
        self.assertEqual(own, runfile._process_start(os.getpid()))
        self.assertLess(runfile._boot_instant(), own / 10**7 - EPOCH)  # this process started after the boot

    @unittest.skipUnless(REAL, "the command line and the creation time are read only on Windows and macOS")
    def test_a_claim_with_the_real_reads_takes_over_a_live_pid_that_is_not_pendify(self):
        # Mutation: the default identity left out of RunFile. Red: the 12-08 fault, the file handed back.
        if runfile.PROGRAM in sys.executable:
            self.skipTest("this interpreter's own path names the package")
        tmp = support.temp_dir()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name)
        other = self.child()
        (folder / runfile.FILE_NAME).write_text(json.dumps({"pid": other.pid, "port": PORT, "version": "0.1.15",
                                                             "secret": SECRET, "started": None}), encoding="utf-8")
        start = runfile.RunFile(folder)
        self.assertIsNone(start.claim())
        start.release()


class PageProofTest(unittest.TestCase):
    def setUp(self):
        tmp = support.temp_dir()
        self.addCleanup(tmp.cleanup)
        state = pairing.PairingState(config.ConfigStore(Path(tmp.name)), lambda secret: worker.Refused(),
                                     clock=support.FakeClock())
        self.page = page.PairingPage(state)
        self.page.start()
        self.addCleanup(self.page.close)

    def test_the_page_proves_its_run_files_secret_and_no_other(self):
        # Mutation: the route answers any secret's proof, or the secret itself. Red: REFUTED and the body checked.
        # Mutation: the route served before the publish writes a secret. Red: UNKNOWN expected.
        self.assertEqual(runfile.ask_page(self.page.port, SECRET), runfile.UNKNOWN)  # no run handed yet: 404
        self.page.run = types.SimpleNamespace(secret=SECRET)
        self.assertEqual(runfile.ask_page(self.page.port, SECRET), runfile.PROVEN)
        self.assertEqual(runfile.ask_page(self.page.port, "f" * 32), runfile.REFUTED)
        for nonce, status in (("ab" * 16, 200), ("AB" * 16, 400), ("ab", 400), ("", 400)):
            with self.subTest(nonce=nonce):
                connection = http.client.HTTPConnection("127.0.0.1", self.page.port, timeout=5)
                self.addCleanup(connection.close)
                connection.request("GET", f"{runfile.PROOF_PATH}?nonce={nonce}")
                answer = connection.getresponse()
                body = answer.read().decode()
                self.assertEqual(answer.status, status)
                self.assertNotIn(SECRET, body)
                if status == 200:
                    self.assertEqual(body, runfile.holder_proof(SECRET, nonce))

    def test_a_port_with_no_page_or_another_server_proves_nothing(self):
        # Mutation: a refused connection read as a refutation. Red: a page that is stopping loses its holder's file.
        # Mutation: any 200 read as the proof. Red: another program's server on the port keeps the file.
        self.page.close()
        self.assertEqual(runfile.ask_page(self.page.port, SECRET, timeout=1), runfile.UNKNOWN)

        class Other(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"hello")

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Other)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.assertEqual(runfile.ask_page(server.server_address[1], SECRET), runfile.REFUTED)


if __name__ == "__main__":
    unittest.main()
