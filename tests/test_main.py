"""MainCommandTest: the two commands, `ping <kind>` for the bench and the page with its driver."""
import contextlib
import html
import http.client
import http.server
import io
import json
import os
import re
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import unittest
import unittest.mock
import urllib.parse
import urllib.request
from pathlib import Path

import support
from support import LINK_ID, SECRET, error

config = support.module("config")
entry = support.module("__main__")
page = support.module("page")
runfile = support.module("runfile")
update = support.module("update")
watcher = support.module("watcher")
worker = support.module("worker")

SENT = (200, {"result": "sent", "devices": 1, "sent": 1, "reasons": {"sent": 1}})
TOKEN = "fake-Token_0123"  # a test vector, never a client's
RUN_FILE = "run.json"
RACE_WINDOWS_ONLY = ("a remove refused while another handle holds the file, a sharing violation, is a Windows "
                     "behavior; elsewhere the remove succeeds and this race does not arise")
NO_SIGBREAK = "Ctrl+Break is a Windows console signal: this platform has no signal.SIGBREAK"
READ_ONLY_WINDOWS_ONLY = ("the read-only attribute refuses a remove on Windows only; elsewhere the folder's "
                          "mode decides and this file is removed")
ROOT_WRITES = "root writes into a folder whatever its mode, so no folder can refuse it a new file"
EVERYONE = "*S-1-1-0"  # the well-known SID of Everyone: a deny for it binds this user, no account name looked up
QUIT_TOKEN = re.compile(r'<form method="post" action="/quit"><input type="hidden" name="token" value="([^"]+)">')
# The closing copy's port: below the dynamic range, so the page a start serves itself can never have it.
CLOSING_PORT = 1023
CLOSING_BOUND = 15.0  # how long a start waits for a closing copy to let its run file go
PAGE_LINE = re.compile(r"page: (http://127\.0\.0\.1:\d+/)\n")
# Test vectors: the version a newer copy runs, an older and a newer holder's, and a run file's replace secret.
NEWER, OLDER, NEWEST = "0.2.0", "0.1.9", "0.10.0"
RUN_SECRET = "0123456789abcdef" * 2
STARTED = 133_000_000_000_000_000  # a test vector: a holder's creation time as GetProcessTimes gives it


def published(record):
    """`record`, a record this start wrote, with its replace secret checked, 32 hex digits, and its start time
    checked, this process's creation time, and both left out: a secret is never compared by value. Anything else as
    it is."""
    if not isinstance(record, dict) or not {"secret", "started"} & record.keys():
        return record
    if "secret" in record and re.fullmatch(r"[0-9a-f]{32}", str(record["secret"])) is None:
        raise AssertionError(f"not a replace secret: {record['secret']!r}")
    if "started" in record and record["started"] != runfile.process_started():
        raise AssertionError(f"not this process's start time: {record['started']!r}")
    return {key: value for key, value in record.items() if key not in ("secret", "started")}


def answers(port):
    """True when something accepts a connection on 127.0.0.1:port."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


class FakeClock:
    """The re-read windows of a start on a clock that moves only when the start waits; each wait first plays
    the next of `moves`, the other start's steps, in order."""

    def __init__(self, *moves):
        self.now, self.moves = 0.0, list(moves)

    def clock(self):
        return self.now

    def sleep(self, seconds):
        if self.moves:
            self.moves.pop(0)()
        self.now += seconds


class FakeTray:
    """The icon by the clock in a test run, never a real one: it keeps what main built it with and, in `moments`,
    its start and its close in order, each with what `watched` answered of its url at that moment (None without);
    in `waits`, each wait of the main loop as (the stop it was given, its seconds, the thread it ran on)."""

    def __init__(self, url, on_open, on_pause, on_resume, on_quit, paused, words, icon_path, update_ready=None,
                 on_restart=None, watched=None):
        self.url, self.on_open, self.on_pause, self.on_resume = url, on_open, on_pause, on_resume
        self.on_quit, self.paused, self.words, self.icon_path = on_quit, paused, words, icon_path
        self.update_ready, self.on_restart = update_ready, on_restart
        self.watched, self.moments, self.waits = watched, [], []

    def start(self):
        self.moments.append(("start", self.watched and self.watched(self.url)))

    def wait(self, stop, seconds):
        self.waits.append((stop, seconds, threading.current_thread()))
        return stop.wait(seconds)

    def close(self):
        self.moments.append(("close", self.watched and self.watched(self.url)))


class FakeUpdater:
    """The update in a test run, never PyPI: keeps what main built it with and, in `moments`, its start, its close
    and its wait for a running install in order, each with what `watched` answered at that moment (None without);
    its snapshot answers `seen`."""

    def __init__(self, current_version, mode, restart, folder=None, watched=None):
        self.current_version, self.mode, self.restart, self.folder = current_version, mode, restart, folder
        self.watched, self.moments = watched, []
        self.restart_requested = threading.Event()
        self.restart_opens_page = True
        self.seen = {"state": "none", "version": None, "error": None}

    def snapshot(self):
        return dict(self.seen)

    def wait(self, timeout):
        self.moments.append(("wait", timeout, self.watched and self.watched()))
        return True

    def start(self):
        self.moments.append(("start", self.watched and self.watched()))

    def close(self):
        self.moments.append(("close", self.watched and self.watched()))


def deny_new_files(case, folder):
    """The folder refuses a new file while the case runs: a deny entry on Windows, where a read-only attribute
    does not stop a create, and a mode without write elsewhere."""
    if os.name == "nt":
        subprocess.run(["icacls", str(folder), "/deny", EVERYONE + ":(WD,AD)"], check=True, capture_output=True,
                       timeout=30)
        case.addCleanup(subprocess.run, ["icacls", str(folder), "/remove:d", EVERYONE], check=True,
                        capture_output=True, timeout=30)
    else:
        if os.geteuid() == 0:
            case.skipTest(ROOT_WRITES)
        os.chmod(folder, 0o555)
        case.addCleanup(os.chmod, folder, 0o755)
    with case.assertRaises(PermissionError):  # the precondition: this user really cannot add a file there
        open(folder / "a probe of the case", "x").close()


class FakeHolderPage:
    """An older copy's page in a test run: answers every POST with `status` and keeps its path and form; `release`,
    when given, runs before the answer, as the holder lets its run file go."""

    def __init__(self, status, release=None):
        self.posts, fake = [], self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8")
                fake.posts.append((self.path, urllib.parse.parse_qs(body)))
                if release is not None:
                    release()
                self.send_response(status)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):  # nothing on the test run's output
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class MainCommandTest(unittest.TestCase):
    def setUp(self):
        tmp = support.temp_dir()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name) / "a data dir"
        self.store = config.ConfigStore(self.data)
        self.run_file = self.store.path.parent / RUN_FILE
        # A lockfile that is never written: every run of the entry point watches a client that is not there,
        # never the real one, unless a case points it at a fake.
        self.no_client = Path(tmp.name) / "no client" / "lockfile"
        self.beeps = []  # what the entry point's beep seam heard: every run passes it, so no test run beeps
        self.boxes = []  # what the message box seam showed: every run passes it, so no test run shows one
        # A holder here is a live process the case names (the one that started the test, or a child), never a
        # PendiFy: each is taken as the copy that wrote its record. Telling them apart is test_runfile_identity's.
        identity = unittest.mock.patch.object(runfile, "is_holder", lambda record, path: True)
        identity.start()
        self.addCleanup(identity.stop)

    def fake(self, answer):
        fake = support.FakeWorker(answer)
        self.addCleanup(fake.close)
        return fake

    def run_main(self, *argv, **kwargs):
        out, err = io.StringIO(), io.StringIO()
        kwargs.setdefault("beep", lambda: self.beeps.append("beep"))
        kwargs.setdefault("box", self.boxes.append)
        kwargs.setdefault("autostart", support.silent_autostart())  # never the Run key
        kwargs.setdefault("console", lambda: True)  # a console is attached unless a case says there is none
        kwargs.setdefault("tray", FakeTray)  # never a real icon by the clock
        kwargs.setdefault("updater", FakeUpdater)  # never PyPI, never pip
        kwargs.setdefault("spawn", lambda command, **options: self.fail(f"a copy started: {command}"))
        kwargs.setdefault("terminate", lambda *args: self.fail(f"a process ended: {args}"))  # never a real one
        if "--client-lockfile" not in argv:
            argv = ("--client-lockfile", str(self.no_client)) + argv
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = entry.main(list(argv), **kwargs)
            except SystemExit as leaving:
                code = leaving.code
        return code, out.getvalue(), err.getvalue()

    def test_ping_sends_the_stored_pair_and_prints_one_line(self):
        # Mutation: ping reads the pair before the options are applied. Red: the real profile is read.
        self.store.set_typed(LINK_ID, SECRET)
        fake = self.fake(lambda path, body: SENT)
        for argv in (["--data-dir", str(self.data), "--worker", fake.base, "ping", "lol_queue_found"],
                     ["ping", "lol_queue_found", "--data-dir", self.data.as_posix(), "--worker", fake.base]):
            with self.subTest(argv=argv):
                self.assertEqual(self.run_main(*argv), (0, "sent\n", ""))
        self.assertEqual(fake.bodies(), [{"linkId": LINK_ID, "secret": SECRET, "kind": "lol_queue_found"}] * 2)

    def test_each_ping_answer_prints_its_fixed_line(self):
        # Mutation: the refused line prints the answer body. Red: a different line.
        self.store.set_typed(LINK_ID, SECRET)
        answers = [(error("link_refused", 403), 1, entry.REFUSED_LINE),
                   (error("throttled", 429), 1, "not delivered (HTTP 429)"),
                   (None, 1, "failed: TimeoutError")]
        for reply, code, line in answers:
            with self.subTest(line=line):
                fake = self.fake(lambda path, body, reply=reply: reply)
                result = self.run_main("--data-dir", str(self.data), "--worker", fake.base, "ping",
                                       "lol_match_started", timeout=0.2)
                self.assertEqual(result, (code, line + "\n", ""))
                self.assertNotIn(SECRET, result[1])
                self.assertNotIn(LINK_ID, result[1])

    def test_ping_without_a_pair_says_so_and_writes_nothing(self):
        # Mutation: ping loads the config, which mints on a first load. Red: a config file appears.
        fake = self.fake(lambda path, body: SENT)
        self.assertEqual(self.run_main("--data-dir", str(self.data), "--worker", fake.base, "ping", "lol_queue_found"),
                         (2, entry.NOT_LINKED_LINE + "\n", ""))
        self.assertFalse(self.store.path.exists())
        self.store.load()
        self.assertEqual(self.run_main("--data-dir", str(self.data), "--worker", fake.base, "ping",
                                       "lol_queue_found")[0], 2)
        self.assertEqual(fake.requests, [])

    def test_hostile_arguments_are_refused_before_any_call(self):
        # Mutation: --worker accepts any address. Red: exit 0 against a non-loopback address.
        self.store.set_typed(LINK_ID, SECRET)
        fake = self.fake(lambda path, body: SENT)
        for argv in (["ping"], ["ping", ""], ["ping", "match_found"], ["ping", "lol_queue_found", "extra"],
                     ["--worker", "https://example.com", "ping", "lol_queue_found"],
                     ["--worker", "", "ping", "lol_queue_found"], ["--data-dir", "", "ping", "lol_queue_found"],
                     ["unknown"]):
            with self.subTest(argv=argv):
                code, out, err = self.run_main("--data-dir", str(self.data), "--worker", fake.base, *argv)
                self.assertEqual((code, out), (2, ""))
                self.assertNotIn(SECRET, err)
        self.assertEqual(fake.requests, [])

    def test_the_page_opens_while_unlinked_and_its_driver_stores_the_link(self):
        # Mutation: the driver loop never ticks. Red: the fake Worker never sees a check.
        checked = threading.Event()
        fake = self.fake(lambda path, body: (checked.set(), (200, {"linkId": LINK_ID}))[1])
        opened, stop, result = [], threading.Event(), {}

        def opener(url):
            opened.append(url)
            request = urllib.request.Request(url + "state")  # the browser's first fetch: the page is open
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=5) as answer:
                result["state"] = json.loads(answer.read())
            return True

        thread = threading.Thread(target=lambda: result.update(
            run=self.run_main("--data-dir", str(self.data), "--worker", fake.base, opener=opener, stop=stop)))
        thread.start()
        self.assertTrue(checked.wait(5))
        stop.set()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(opened), 1)
        self.assertRegex(opened[0], r"^http://127\.0\.0\.1:\d+/$")
        self.assertEqual((result["state"]["state"], result["state"]["showCode"]), ("waiting", True))
        self.assertEqual(result["run"], (0, f"page: {opened[0]}\n", ""))
        self.assertEqual(self.store.read().link_id, LINK_ID)
        self.assertEqual(fake.bodies(), [{"secret": self.store.read().secret}])

    def test_a_start_by_a_person_opens_the_page_once_linked(self):
        # Mutation: the browser opened only while the code shows. Red: the opener is never called on a linked PC.
        self.store.set_typed(LINK_ID, SECRET)
        opened, stop = [], threading.Event()
        stop.set()
        code, out, err = self.run_main("--data-dir", str(self.data), "--worker", "http://127.0.0.1:9",
                                       opener=lambda url: opened.append(url) or True, stop=stop)
        self.assertEqual((code, err, len(opened)), (0, "", 1))
        self.assertRegex(opened[0], r"^http://127\.0\.0\.1:\d+/$")
        self.assertEqual(out, f"page: {opened[0]}\n")

    def test_a_quiet_start_opens_nothing_linked_or_not(self):
        # Mutation: --quiet no longer guards the opener. Red: the opener is called at logon.
        for linked in (False, True):
            with self.subTest(linked=linked):
                if linked:
                    self.store.set_typed(LINK_ID, SECRET)
                opened, stop = [], threading.Event()
                stop.set()
                code, out, err = self.run_main("--data-dir", str(self.data), "--worker", "http://127.0.0.1:9",
                                               "--quiet", opener=lambda url: opened.append(url) or True, stop=stop)
                self.assertEqual((code, opened, err), (0, [], ""))
                self.assertRegex(out, r"^page: http://127\.0\.0\.1:\d+/\n$")
                self.assertEqual(self.store.read().link_id is not None, linked)

    def read_run(self):
        try:
            return json.loads(self.run_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def run_in_thread(self, *argv, stop, **kwargs):
        result = {}
        thread = threading.Thread(target=lambda: result.update(run=self.run_main(*argv, stop=stop, **kwargs)))
        thread.start()
        return thread, result

    def test_a_second_start_against_a_live_holder_exits_0_with_one_line_and_starts_no_server(self):
        # Mutation: the liveness check removed (every holder read as gone). Red: a second page starts.
        self.run_file.parent.mkdir(parents=True)
        # The process that started this test, alive, running this version: a second start, not a newer copy.
        holder = {"pid": os.getppid(), "port": 54321, "version": update.RUNNING_VERSION}
        self.run_file.write_text(json.dumps(holder), encoding="utf-8")
        opened, stop = [], threading.Event()
        thread, result = self.run_in_thread("--data-dir", str(self.data), "--worker", "http://127.0.0.1:9",
                                            opener=opened.append, stop=stop)
        thread.join(2)
        stop.set()
        thread.join(5)
        self.assertEqual(result["run"], (0, entry.ALREADY_RUNNING_LINE + "\n", ""))
        self.assertEqual(opened, ["http://127.0.0.1:54321/"])
        self.assertEqual(json.loads(self.run_file.read_text(encoding="utf-8")), holder)
        self.assertFalse(self.store.path.exists())  # no page, so no first load of the config

    def test_a_run_file_whose_pid_is_gone_or_that_is_unreadable_is_taken_over_and_removed_at_exit(self):
        # Mutation: the liveness check removed (every holder read as alive). Red: the gone holder blocks the start.
        gone = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"], capture_output=True, text=True,
                              timeout=30)
        self.run_file.parent.mkdir(parents=True)
        for name, text in (("gone pid", json.dumps({"pid": int(gone.stdout), "port": 54321})), ("empty", ""),
                           ("corrupt", "{"), ("no pid", json.dumps({"port": 54321}))):
            with self.subTest(case=name):
                self.run_file.write_text(text, encoding="utf-8")
                seen, stop = {}, threading.Event()

                def opener(url, seen=seen, stop=stop):
                    seen.update(url=url, run=self.read_run())
                    stop.set()
                    return True

                code, out, err = self.run_main("--data-dir", str(self.data), "--worker", "http://127.0.0.1:9",
                                               opener=opener, stop=stop)
                self.assertEqual((code, out, err), (0, f"page: {seen.get('url')}\n", ""))
                self.assertEqual(published(seen["run"]), {"pid": os.getpid(), "version": update.RUNNING_VERSION,
                                                          "port": int(seen["url"].split(":")[2].strip("/"))})
                self.assertFalse(self.run_file.exists())

    def closing_holder(self):
        """A copy still closing after its quit: alive (the process that started this test), its port published
        and its record marked closing."""
        self.run_file.parent.mkdir(parents=True, exist_ok=True)
        record = {"pid": os.getppid(), "port": CLOSING_PORT, "closing": True}
        self.run_file.write_text(json.dumps(record), encoding="utf-8")
        return record

    def test_the_stop_marks_the_run_file_closing_before_it_waits_for_the_watcher(self):
        # Mutation: the mark written after the joins. Red: the record still reads not closing while the stop waits
        # for a watcher that takes time.
        client_fake = support.FakeClient(phase="ReadyCheck")
        self.addCleanup(client_fake.close)
        lockfile = self.no_client.parent.parent / "a client" / "lockfile"
        lockfile.parent.mkdir(parents=True)
        lockfile.write_text(f"LeagueClient:4242:{client_fake.port}:{TOKEN}:https", encoding="utf-8")
        opened, seen, stop = [], {}, threading.Event()

        def delay():  # the watcher's accept delay: its thread is still in it when the program stops
            running = os.path.getsize(self.run_file)  # the size only: a read could hold the file under the mark
            stop.set()
            deadline = time.monotonic() + 2
            while os.path.getsize(self.run_file) == running and time.monotonic() < deadline:
                time.sleep(0.01)
            seen["record"] = self.read_run()
            return 0

        code, out, err = self.run_main("--data-dir", str(self.data), "--worker", "http://127.0.0.1:9",
                                       "--client-lockfile", str(lockfile),
                                       opener=lambda url: opened.append(url) or True, stop=stop, delay=delay)
        port = int(opened[0].split(":")[2].strip("/"))
        record = {"pid": os.getpid(), "port": port, "version": update.RUNNING_VERSION, "closing": True}
        self.assertEqual((code, err, published(seen.get("record"))), (0, "", record))
        self.assertFalse(self.run_file.exists())  # released after the joins, as before

    def test_a_start_against_a_closing_holder_waits_for_its_release_then_starts_its_own_page(self):
        # Mutation: the closing mark ignored. Red: the closing copy's page opened and no page of its own started.
        # Mutation: the wait bounded by REREAD_SECONDS. Red: the page-not-known line before the release at 3 s.
        steps = round(3 / runfile.REREAD_STEP)  # the closing copy lets its file go 3 fake seconds in
        for flags, opens in (((), 1), (("--quiet",), 0)):
            with self.subTest(flags=flags):
                self.closing_holder()
                clock = FakeClock(*[lambda: None] * (steps - 1), self.run_file.unlink)
                opened, stop = [], threading.Event()
                stop.set()  # the start that goes on ends at its first tick
                code, out, err = self.run_main("--data-dir", str(self.data), "--worker", "http://127.0.0.1:9",
                                               *flags, opener=lambda url, opened=opened: opened.append(url) or True,
                                               stop=stop, clock=clock.clock, sleep=clock.sleep)
                served = PAGE_LINE.fullmatch(out)
                self.assertEqual((code, err, served is not None), (0, "", True), out)
                self.assertEqual(opened, [served.group(1)] * opens)
                self.assertNotIn(f"http://127.0.0.1:{CLOSING_PORT}/", opened)
                self.assertAlmostEqual(clock.now, 3.0)
                self.assertFalse(self.run_file.exists())  # its own run file, released at its own stop

    def test_a_closing_holder_that_never_lets_go_ends_as_the_page_not_known_and_opens_nothing(self):
        # Mutation: the closing check at the bound removed. Red: the closing copy's page opened.
        # Mutation: the bound doubled. Red: the fake clock reads past it.
        for flags, line in (((), entry.PAGE_NOT_KNOWN_LINE), (("--quiet",), entry.QUIET_RUNNING_LINE)):
            with self.subTest(flags=flags):
                record = self.closing_holder()
                clock, opened, stop = FakeClock(), [], threading.Event()
                stop.set()  # a start that wrongly goes on ends at its first tick
                result = self.run_main("--data-dir", str(self.data), "--worker", "http://127.0.0.1:9", *flags,
                                       opener=opened.append, stop=stop, clock=clock.clock, sleep=clock.sleep)
                self.assertEqual((result, opened, self.read_run()), ((0, line + "\n", ""), [], record))
                self.assertGreaterEqual(clock.now, CLOSING_BOUND)
                self.assertLess(clock.now, CLOSING_BOUND + 2 * runfile.REREAD_STEP)
                self.assertFalse(self.store.path.exists())  # no page, so no first load of the config

    def test_the_watcher_runs_beside_the_page_and_dry_turns_the_accept_off(self):
        # Mutation: --dry ignored, the accept left on. Red: an accept posted under --dry.
        self.store.set_typed(LINK_ID, SECRET)
        fake = self.fake(lambda path, body: SENT)
        client_fake = support.FakeClient(phase="ReadyCheck")
        self.addCleanup(client_fake.close)
        lockfile = self.no_client.parent.parent / "a client" / "lockfile"
        lockfile.parent.mkdir(parents=True)
        lockfile.write_text(f"LeagueClient:4242:{client_fake.port}:{TOKEN}:https", encoding="utf-8")
        for argv, posts, line in ((["--dry"], 0, watcher.DRY_LINE), ([], 1, watcher.ACCEPTED_LINE)):
            with self.subTest(argv=argv):
                stop, pings = threading.Event(), len(fake.requests)
                accepts = client_fake.count("POST", support.CLIENT_ACCEPT_PATH)
                thread, result = self.run_in_thread("--data-dir", str(self.data), "--worker", fake.base,
                                                    "--client-lockfile", str(lockfile), *argv, opener=lambda url: True,
                                                    stop=stop, delay=lambda: 0)
                fake.wait_for(pings + 1, limit=3)
                stop.set()
                thread.join(5)
                code, out, err = result["run"]
                self.assertEqual(code, 0)
                self.assertEqual(client_fake.count("POST", support.CLIENT_ACCEPT_PATH) - accepts, posts)
                self.assertEqual(fake.bodies()[pings:],
                                 [{"linkId": LINK_ID, "secret": SECRET, "kind": "lol_queue_found"}])
                lines = out.splitlines()
                self.assertRegex(lines[0], r"^page: http://127\.0\.0\.1:\d+/$")
                self.assertIn(watcher.CONNECTED_LINE, lines)
                self.assertIn(line, lines)
                self.assertEqual(err, "")
                for value in (TOKEN, SECRET, LINK_ID):
                    self.assertNotIn(value, out)
                self.assertFalse(self.run_file.exists())

    def test_the_entry_point_beeps_through_its_seam_and_a_test_run_beeps_nothing(self):
        # Mutation: main ignores its beep seam, the Alerter keeps the sounding default. Red: the seam hears
        # no beep.
        self.store.set_typed(LINK_ID, SECRET)
        fake = self.fake(lambda path, body: SENT)
        client_fake = support.FakeClient(phase="ReadyCheck")
        self.addCleanup(client_fake.close)
        lockfile = self.no_client.parent.parent / "a client" / "lockfile"
        lockfile.parent.mkdir(parents=True)
        lockfile.write_text(f"LeagueClient:4242:{client_fake.port}:{TOKEN}:https", encoding="utf-8")
        stop = threading.Event()
        thread, result = self.run_in_thread("--data-dir", str(self.data), "--worker", fake.base,
                                            "--client-lockfile", str(lockfile), "--dry",
                                            opener=lambda url: True, stop=stop)
        fake.wait_for(1, limit=3)
        stop.set()
        thread.join(5)
        self.assertEqual((result["run"][0], fake.bodies(), self.beeps),
                         (0, [{"linkId": LINK_ID, "secret": SECRET, "kind": "lol_queue_found"}], ["beep"]))

    @unittest.skipIf(os.name != "nt", RACE_WINDOWS_ONLY)
    def test_a_start_that_loses_the_race_reads_the_winners_record_and_opens_its_page(self):
        # Mutation: the re-read removed, a refused remove read at once. Red: "cannot start" and exit 1 where the
        # winner's record shows within the window, and no page where its port comes only after the claim.
        self.run_file.parent.mkdir(parents=True)
        winner, port = os.getppid(), 54321  # the process that started this test: alive, and not this start
        url, stop = f"http://127.0.0.1:{port}/", threading.Event()
        stop.set()  # a start that wrongly goes on ends at its first tick
        # The winner runs this version, as its claim writes it: a start of the same program, never replaced.
        winner_record = {"pid": winner, "version": update.RUNNING_VERSION}
        roads = (("its record shows with its port", [{**winner_record, "port": port}], entry.ALREADY_RUNNING_LINE,
                  [url]),
                 ("its port comes after the claim", [{**winner_record, "port": None}, {**winner_record, "port": port}],
                  entry.ALREADY_RUNNING_LINE, [url]),
                 ("its port never comes", [{**winner_record, "port": None}], entry.PAGE_NOT_KNOWN_LINE, []))
        for road, records, line, pages in roads:
            with self.subTest(road=road):
                with open(self.run_file, "w", encoding="utf-8") as held:  # the winner's handle, no record yet

                    def write(record, held=held):  # the winner's next step, played at a wait of this start
                        held.seek(0)
                        held.truncate()
                        json.dump(record, held)
                        held.flush()

                    clock, opened = FakeClock(*[lambda record=record: write(record) for record in records]), []
                    result = self.run_main("--data-dir", str(self.data), "--worker", "http://127.0.0.1:9",
                                           opener=opened.append, stop=stop, clock=clock.clock, sleep=clock.sleep)
                    kept = self.run_file.exists()
                self.assertEqual((result, opened, kept), ((0, line + "\n", ""), pages, True))
                self.assertFalse(self.store.path.exists())  # no page, so no first load of the config
        # A folder in the run file's place is no race: that start still cannot go on, and its line names the file.
        self.run_file.unlink()
        self.run_file.mkdir()
        self.assertEqual(self.run_main("--data-dir", str(self.data), "--worker", "http://127.0.0.1:9",
                                       opener=[].append, stop=stop),
                         (1, entry.CLAIM_FAILED_LINE.format(path=self.run_file) + "\n", ""))

    @unittest.skipIf(os.name != "nt", READ_ONLY_WINDOWS_ONLY)
    def test_a_read_only_stale_run_file_naming_no_pid_cannot_start_and_its_line_names_the_file(self):
        # Mutation: the probe removed, the refused remove read as a race at once. Red: "already running" and exit 0.
        self.run_file.parent.mkdir(parents=True)
        stale = {"pid": None, "port": None}
        self.run_file.write_text(json.dumps(stale), encoding="utf-8")
        os.chmod(self.run_file, stat.S_IREAD)  # the read-only attribute: the remove is refused
        self.addCleanup(os.chmod, self.run_file, stat.S_IREAD | stat.S_IWRITE)
        clock, opened, stop = FakeClock(), [], threading.Event()
        stop.set()
        for start in ("first", "next"):  # every start from then on says the same
            with self.subTest(start=start):
                result = self.run_main("--data-dir", str(self.data), "--worker", "http://127.0.0.1:9",
                                       opener=opened.append, stop=stop, clock=clock.clock, sleep=clock.sleep)
                self.assertEqual(result, (1, entry.CLAIM_FAILED_LINE.format(path=self.run_file) + "\n", ""))
        self.assertEqual((opened, json.loads(self.run_file.read_text(encoding="utf-8"))), ([], stale))
        self.assertFalse(self.store.path.exists())  # no page, so no first load of the config

    def test_a_config_folder_that_takes_no_new_file_cannot_start_and_its_line_names_the_folder(self):
        # Mutation: the open's PermissionError read as a race. Red: "already running" and exit 0.
        folder = self.run_file.parent
        folder.mkdir(parents=True)
        deny_new_files(self, folder)
        clock, opened, stop = FakeClock(), [], threading.Event()
        stop.set()
        result = self.run_main("--data-dir", str(self.data), "--worker", "http://127.0.0.1:9",
                               opener=opened.append, stop=stop, clock=clock.clock, sleep=clock.sleep)
        self.assertEqual((result, opened, self.run_file.exists(), self.store.path.exists()),
                         ((1, entry.FOLDER_FAILED_LINE.format(path=folder) + "\n", ""), [], False, False))

    def test_a_data_dir_under_a_regular_file_cannot_start_and_its_line_names_the_folder(self):
        # Mutation: the mkdir's FileExistsError left uncaught in claim(). Red: the run file line, not the folder's.
        blocker = self.data.parent / "a regular file"
        blocker.write_text("not a folder", encoding="utf-8")
        data = blocker / "data"
        folder = config.ConfigStore(data).path.parent
        clock, opened, stop = FakeClock(), [], threading.Event()
        stop.set()
        result = self.run_main("--data-dir", str(data), "--worker", "http://127.0.0.1:9",
                               opener=opened.append, stop=stop, clock=clock.clock, sleep=clock.sleep)
        self.assertEqual((result, opened, self.boxes, blocker.read_text(encoding="utf-8")),
                         ((1, entry.FOLDER_FAILED_LINE.format(path=folder) + "\n", ""), [], [], "not a folder"))

    def test_with_no_console_each_start_diagnosis_also_reaches_the_message_box_with_its_line(self):
        # Mutation: the box skipped. Red: the box shows nothing where no console is attached.
        self.run_file.parent.mkdir(parents=True)
        stop = threading.Event()
        stop.set()

        def already_running():
            record = {"pid": os.getppid(), "port": 54321, "version": update.RUNNING_VERSION}  # this version's copy
            self.run_file.write_text(json.dumps(record), encoding="utf-8")
            return entry.ALREADY_RUNNING_LINE, 0

        def cannot_start():
            self.run_file.unlink()
            self.run_file.mkdir()  # a folder in the run file's place
            return entry.CLAIM_FAILED_LINE.format(path=self.run_file), 1

        def config_sentence():
            self.run_file.rmdir()
            self.store.path.mkdir()  # a folder in the config file's place: it can be neither read nor written
            return config.UNAVAILABLE.format(path=self.store.path), 1

        for diagnosis in (already_running, cannot_start, config_sentence):
            with self.subTest(diagnosis=diagnosis.__name__):
                line, code = diagnosis()
                for attached, shown in ((True, []), (False, [line])):
                    del self.boxes[:]
                    result = self.run_main("--data-dir", str(self.data), "--worker", "http://127.0.0.1:9",
                                           opener=lambda url: True, stop=stop,
                                           console=lambda attached=attached: attached)
                    self.assertEqual((result, self.boxes), ((code, line + "\n", ""), shown))

    @unittest.skipUnless(hasattr(signal, "SIGBREAK"), NO_SIGBREAK)
    def test_ctrl_break_stops_the_page_and_the_watcher_and_removes_the_run_file(self):
        # Mutation: _break_as_interrupt installs no handler. Red: the break reaches this case's guard and the
        # program runs on until the case stops it.
        guard, returned, seen, stop = [], threading.Event(), {}, threading.Event()
        previous = signal.signal(signal.SIGBREAK, lambda number, frame: guard.append(number))
        self.addCleanup(signal.signal, signal.SIGBREAK, previous)
        baseline = threading.active_count()

        def breaker():
            deadline = time.monotonic() + 5
            while (self.read_run() or {}).get("port") is None and time.monotonic() < deadline:
                time.sleep(0.02)
            seen["port"] = (self.read_run() or {}).get("port")
            signal.raise_signal(signal.SIGBREAK)
            if not returned.wait(4):  # the break never reached the program: end it so the case can say so
                seen["fallback"] = True
                stop.set()

        breaking = threading.Thread(target=breaker)
        breaking.start()
        code, out, err = self.run_main("--data-dir", str(self.data), "--worker", "http://127.0.0.1:9",
                                       opener=lambda url: True, stop=stop)
        returned.set()
        breaking.join(5)
        deadline = time.monotonic() + 2
        while threading.active_count() > baseline and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual((code, err, guard, seen.get("fallback", False)), (0, "", [], False))
        self.assertEqual((self.run_file.exists(), answers(seen["port"]), threading.active_count() <= baseline),
                         (False, False, True))

    def test_quit_on_the_page_stops_the_program_removes_the_run_file_and_exits_0(self):
        # Mutation: the run file kept at the stop. Red: the run file is still there after the exit.
        opened, stop = [], threading.Event()
        thread, result = self.run_in_thread("--data-dir", str(self.data), "--worker", "http://127.0.0.1:9",
                                            opener=lambda url: opened.append(url) or True, stop=stop)
        deadline = time.monotonic() + 5
        while not opened and time.monotonic() < deadline:
            time.sleep(0.02)
        port = int(opened[0].split(":")[2].strip("/"))

        def request(method, path, body=None):
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                headers = {"Host": f"127.0.0.1:{port}", "Accept-Language": "en"}
                if body is not None:
                    headers["Content-Type"] = "application/x-www-form-urlencoded"
                connection.request(method, path, body=body, headers=headers)
                response = connection.getresponse()
                return response.status, response.read().decode("utf-8")
            finally:
                connection.close()

        token = QUIT_TOKEN.search(request("GET", "/")[1])
        status, body = request("POST", "/quit", urllib.parse.urlencode({"token": token.group(1) if token else ""}))
        thread.join(5)
        outcome = (status, thread.is_alive(), self.run_file.exists(), answers(port))
        stop.set()
        thread.join(5)
        self.assertEqual(outcome, (200, False, False, False))
        self.assertEqual(result["run"], (0, f"page: {opened[0]}\n", ""))
        for key in ("stopped", "start_again"):
            self.assertIn(html.escape(page.WORDS["en"][key]), body)

    def test_the_icon_by_the_clock_starts_after_the_page_and_closes_after_it_with_its_url_and_its_quit(self):
        # Mutation: on_quit=stop.set. Red: the record does not read closing when the icon's quit sets the stop.
        # Mutation: the icon closed before the page. Red: the page still answers at the icon's close.
        # Mutation: the words of one table. Red: the same words after the language switch on the page.
        # Mutation: no icon under --quiet. Red: the quiet start builds none.
        def page_answers(url):
            return answers(int(url.split(":")[2].strip("/")))

        def request(port, method, path, body=None):
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                headers = {"Host": f"127.0.0.1:{port}"}
                if body is not None:
                    headers["Content-Type"] = "application/x-www-form-urlencoded"
                connection.request(method, path, body=body, headers=headers)
                response = connection.getresponse()
                return response.status, response.read().decode("utf-8")
            finally:
                connection.close()

        # The language is kept across the two starts: none at first, so Spanish, then the one chosen in between.
        for flags, languages in (((), ("es", "en")), (("--quiet",), ("en", "es"))):
            with self.subTest(flags=flags):
                made, opened, seen, read_run = [], [], [], self.read_run

                class Stop(threading.Event):  # keeps the record as it reads when the stop is first set
                    def set(self):
                        if not self.is_set():
                            seen.append(read_run())
                        super().set()

                def tray(*args, made=made, **kwargs):
                    made.append(FakeTray(*args, watched=page_answers, **kwargs))
                    return made[-1]

                stop, opener = Stop(), (lambda url, opened=opened: opened.append(url) or True)
                thread, result = self.run_in_thread("--data-dir", str(self.data), "--worker", "http://127.0.0.1:9",
                                                    *flags, opener=opener, stop=stop, tray=tray)
                deadline = time.monotonic() + 5
                while not (made and made[0].moments) and time.monotonic() < deadline:
                    time.sleep(0.02)
                icon = made[0]
                port = int(icon.url.split(":")[2].strip("/"))
                words = [icon.words()]
                token = QUIT_TOKEN.search(request(port, "GET", "/")[1]).group(1)
                request(port, "POST", "/lang", urllib.parse.urlencode({"token": token, "lang": languages[1]}))
                words.append(icon.words())
                icon.on_open()
                icon.on_pause()
                paused = [icon.paused()]
                icon.on_resume()
                paused.append(icon.paused())
                icon.on_quit()
                thread.join(10)
                self.assertFalse(thread.is_alive())
                self.assertEqual(result["run"], (0, f"page: {icon.url}\n", ""))
                self.assertEqual((len(made), icon.moments), (1, [("start", True), ("close", False)]))
                # Mutation: the main loop waits on the stop alone. Red: no wait reaches the icon, so the menu bar's
                # icon on macOS would never pump AppKit's events and never answer a click.
                self.assertEqual({(given is stop, seconds, ran is thread) for given, seconds, ran in icon.waits},
                                 {(True, entry.TICK_SECONDS, True)})
                self.assertEqual(published(seen[0]),
                                 {"pid": os.getpid(), "port": port, "version": update.RUNNING_VERSION, "closing": True})
                self.assertEqual(opened, [icon.url] * (1 if flags else 2))  # a person's start opens it as well
                self.assertEqual(paused, [True, False])
                self.assertEqual(words, [page.WORDS[languages[0]], page.WORDS[languages[1]]])
                self.assertEqual(Path(icon.icon_path), support.package_dir() / "pendify.ico")
                self.assertTrue(Path(icon.icon_path).is_file())
                self.assertFalse(self.run_file.exists())


    def wait_for_the_page(self):
        deadline = time.monotonic() + 5
        while not (self.read_run() or {}).get("port") and time.monotonic() < deadline:
            time.sleep(0.02)
        return (self.read_run() or {}).get("port")

    def test_the_updater_starts_after_the_page_closes_in_the_finally_and_off_never_starts_it(self):
        # Mutation: the updater started before the page. Red: the page does not answer at its start.
        # Mutation: --no-update ignored. Red: the mode reads auto. Mutation: the close left out of the finally. Red: no
        # close. Mutation: the close moved back after the page's close. Red: ("close", False).
        update = support.module("update")
        for flags, stored, mode in (((), None, "auto"), ((), "notify", "notify"), ((), "off", "off"),
                                    (("--no-update",), None, "off"), (("--no-update",), "notify", "off"),
                                    (("--quiet",), "auto", "auto")):
            with self.subTest(flags=flags, stored=stored):
                self.store.load()
                values = json.loads(self.store.path.read_text(encoding="utf-8"))
                values.pop("update", None)
                values.update({"update": stored} if stored else {})
                self.store.path.write_text(json.dumps(values), encoding="utf-8")
                made, ports = [], []

                def updater(version, mode, restart, folder=None, made=made, ports=ports):
                    made.append(FakeUpdater(version, mode, restart, folder, watched=lambda: answers(ports[0])))
                    return made[-1]

                def tray(url, *args, ports=ports, **kwargs):
                    ports.append(int(url.split(":")[2].strip("/")))
                    return FakeTray(url, *args, **kwargs)

                stop = threading.Event()
                thread, result = self.run_in_thread("--data-dir", str(self.data), "--worker", "http://127.0.0.1:9",
                                                    *flags, opener=lambda url: True, stop=stop, tray=tray,
                                                    updater=updater)
                self.assertTrue(self.wait_for_the_page())
                stop.set()
                thread.join(10)
                self.assertFalse(thread.is_alive())
                self.assertEqual((result["run"][0], result["run"][2]), (0, ""))
                self.assertEqual(len(made), 1)
                self.assertEqual((made[0].current_version, made[0].mode), (update.RUNNING_VERSION, mode))
                self.assertEqual(made[0].moments,
                                 ([] if mode == "off" else [("start", True)]) + [("close", True), ("wait", 60, False)])

    def test_a_restart_asked_from_the_page_spawns_without_quiet_and_carries_dry_data_dir_worker_and_client_lockfile(
            self):
        # Mutation: the copy started before the release. Red: the run file still exists at the start of the copy.
        # Mutation: --quiet kept on a restart the page asked for. Red: the quiet run's copy carries --quiet.
        # Mutation: --quiet dropped from a restart the page did not ask for. Red: that copy has no --quiet.
        # Mutation: --dry, --data-dir, --worker or --client-lockfile left out. Red: the copy's command misses it.
        # Mutation: CREATE_NEW_PROCESS_GROUP left out. Red: the flags read 0x8.
        worker_base = entry._arguments(["--worker", "http://127.0.0.1:9"]).worker
        carried = ["--data-dir", str(self.data), "--worker", str(worker_base), "--client-lockfile", str(self.no_client)]
        for flags, asked, refused, kept in (((), True, False, []), (("--quiet",), True, False, []),
                                            (("--quiet", "--dry"), True, False, ["--dry"]),
                                            (("--quiet",), False, False, ["--quiet"]), ((), True, True, [])):
            with self.subTest(flags=flags, asked=asked, refused=refused):
                made, spawned = [], []

                def spawn(command, refused=refused, spawned=spawned, **options):
                    spawned.append((command, options, self.run_file.exists()))
                    if refused:
                        raise FileNotFoundError(2, "not found")

                def updater(version, mode, restart, folder=None, made=made):
                    made.append(FakeUpdater(version, mode, restart, folder))
                    return made[-1]

                stop = threading.Event()
                thread, result = self.run_in_thread("--data-dir", str(self.data), "--worker", "http://127.0.0.1:9",
                                                    *flags, opener=lambda url: True, stop=stop, updater=updater,
                                                    spawn=spawn)
                self.assertTrue(self.wait_for_the_page())
                # The page's «Reiniciar ahora» asks for a page; a restart that does not (none today) keeps --quiet.
                made[0].restart_opens_page = asked
                made[0].restart_requested.set()  # the flag, then main's quit
                made[0].restart()
                thread.join(10)
                self.assertFalse(thread.is_alive())
                command = [sys.executable, "-m", support.PACKAGE, *kept, *carried]
                detached = ({"creationflags": 0x00000008 | 0x00000200} if os.name == "nt"
                            else {"start_new_session": True})
                self.assertEqual(spawned, [(command, {**detached, "close_fds": True}, False)])
                again = entry._arguments(command[3:])  # the new copy reads back the values this run was given
                self.assertEqual((again.data_dir, again.worker, again.client_lockfile, again.dry, again.quiet),
                                 (self.data, worker_base, self.no_client, "--dry" in kept, "--quiet" in kept))
                code, out, err = result["run"]
                self.assertEqual((code, err), (1 if refused else 0, ""))
                self.assertEqual(out.splitlines()[-1].startswith("page: "), not refused)
                if refused:
                    self.assertEqual(out.splitlines()[-1], entry.RESTART_FAILED_LINE)

    def test_a_grant_seen_by_the_switch_restarts_the_copy_with_its_page_and_never_once_it_stops(self):
        # Mutation: the switch built with no restart. Red: nothing to call at the grant.
        # Mutation: the restart asked without its page. Red: the quiet run's copy carries --quiet.
        # Mutation: a restart asked while the copy stops taken. Red: a copy starts after a plain quit.
        # Mutation: a restart asked before the update exists taken. Red: the start raises.
        # Mutation: the switch's close left out of the stop. Red: no close.
        # Mutation: the grant's restart spawned with no marker. Red: no env carries it.
        update = support.module("update")
        worker_base = entry._arguments(["--worker", "http://127.0.0.1:9"]).worker
        carried = ["--data-dir", str(self.data), "--worker", str(worker_base), "--client-lockfile", str(self.no_client)]
        for granted in (True, False):
            with self.subTest(granted=granted):
                switches, spawned = [], []

                class FakeSwitch:
                    """The page's switch, on with no permission: its ask and its close each ask for the restart, as
                    a grant seen before the update exists and one seen as the copy stops; both are refused."""
                    available = True

                    def __init__(self, store, restart):
                        self.restart, self.moments = restart, []
                        switches.append(self)

                    def enabled(self):
                        return True

                    def granted(self):
                        return False

                    def ask(self):
                        self.moments.append(("ask", self.restart()))
                        return False

                    def close(self):
                        self.moments.append(("close", self.restart()))

                def spawn(command, spawned=spawned, **options):
                    spawned.append((command, options.pop("env", None), self.run_file.exists()))

                def updater(version, mode, restart, folder=None):  # the real one, its restart main's quit
                    return update.Updater(version, mode, restart=restart, folder=folder)

                stop = threading.Event()
                self.addCleanup(stop.set)  # a red never leaves the run serving
                thread, result = self.run_in_thread("--data-dir", str(self.data), "--worker", "http://127.0.0.1:9",
                                                    "--quiet", "--no-update", opener=lambda url: True, stop=stop,
                                                    updater=updater, spawn=spawn, switch=FakeSwitch)
                self.assertTrue(self.wait_for_the_page())
                if granted:
                    self.assertIs(switches[0].restart(), True)  # the switch's poller saw the grant
                else:
                    stop.set()  # a plain quit
                thread.join(10)
                self.assertFalse(thread.is_alive())
                self.assertEqual(result["run"][0], 0)
                self.assertEqual(switches[0].moments, [("ask", False), ("close", False)])
                command = [sys.executable, "-m", support.PACKAGE, *carried]  # no --quiet: the new copy opens its page
                # The new copy carries the marker, through PendiFy.app's launcher, which keeps the environment.
                marked = {**os.environ, entry.GRANT_RESTART_ENV: "1"}
                self.assertEqual(spawned, [(command, marked, False)] if granted else [])
                # An unmarked copy whose ask reads not granted says nothing of a grant restart.
                self.assertNotIn(entry.GRANT_RESTART_UNGRANTED_LINE, result["run"][1])

    def test_a_copy_the_grant_restarted_asks_no_such_restart_and_its_own_restart_drops_the_marker(self):
        # Mutation: the marker not read. Red: the switch is given the restart. Mutation: the marker kept in this
        # copy's environment. Red: the page's restart inherits it. Mutation: a page's restart marked. Red: an env.
        # Mutation: the ask's answer not kept. Red: no line says the grant still reads not granted. Mutation: the line
        # said whatever the answer. Red: it is there with the permission granted.
        self.assertEqual(entry.GRANT_RESTART_ENV, "PENDIFY_GRANT_RESTART")
        self.assertEqual(entry.GRANT_RESTART_UNGRANTED_LINE,
                         "autoaccept: this copy was started by the restart for the Accessibility permission, which "
                         "still reads not granted; no further restart is asked")
        update = support.module("update")
        for allowed in (False, True):
            with self.subTest(granted=allowed):
                made, built, spawned = [], [], []

                class FakeSwitch:
                    available = True

                    def __init__(self, store, restart):
                        built.append(restart)

                    def enabled(self):
                        return True

                    def granted(self):
                        return allowed

                    def ask(self):  # the permission still asked for, and its line said, by the real switch
                        return allowed

                    def close(self):
                        pass

                def updater(version, mode, restart, folder=None, made=made):
                    made.append(update.Updater(version, mode, restart=restart, folder=folder))
                    return made[-1]

                def spawn(command, spawned=spawned, **options):
                    spawned.append((options.get("env"), os.environ.get(entry.GRANT_RESTART_ENV)))

                stop = threading.Event()
                self.addCleanup(stop.set)  # a red never leaves the run serving
                with unittest.mock.patch.dict(os.environ, {entry.GRANT_RESTART_ENV: "1"}):
                    thread, result = self.run_in_thread("--data-dir", str(self.data), "--worker",
                                                        "http://127.0.0.1:9", "--no-update", opener=lambda url: True,
                                                        stop=stop, updater=updater, spawn=spawn, switch=FakeSwitch)
                    self.assertTrue(self.wait_for_the_page())
                    made[0].restart()  # the page's «Reiniciar ahora»
                    thread.join(10)
                self.assertFalse(thread.is_alive())
                self.assertEqual(result["run"][0], 0)
                self.assertEqual(built, [None])  # no restart to ask for: the switch starts no poller
                self.assertEqual(spawned, [(None, None)])  # neither passed nor inherited
                # Said once, and only while the grant this copy was restarted for still reads not granted.
                self.assertEqual(result["run"][1].splitlines().count(entry.GRANT_RESTART_UNGRANTED_LINE),
                                 0 if allowed else 1)

    def test_the_finally_joins_a_running_install_before_the_release(self):
        # Mutation: the wait left out of the finally. Red: no wait among the moments.
        # Mutation: the wait made after the release. Red: the run file is gone at the wait.
        # Mutation: pip's log in another folder. Red: the updater's folder is not the config folder.
        # Mutation: the icon's item wired to the quit. Red: its restart is not the updater's.
        made, trays = [], []

        def updater(version, mode, restart, folder=None, made=made):
            made.append(FakeUpdater(version, mode, restart, folder, watched=self.run_file.exists))
            made[-1].restart = lambda: None  # the updater's own restart, apart from main's quit
            return made[-1]

        def tray(*args, trays=trays, **kwargs):
            trays.append(FakeTray(*args, **kwargs))
            return trays[-1]

        stop = threading.Event()
        self.addCleanup(stop.set)  # a red never leaves the run serving
        thread, result = self.run_in_thread("--data-dir", str(self.data), "--worker", "http://127.0.0.1:9",
                                            opener=lambda url: True, stop=stop, updater=updater, tray=tray)
        self.assertTrue(self.wait_for_the_page())
        # The icon's item reads the updater at each click: no version until it reads ready.
        self.assertIsNone(trays[0].update_ready())
        made[0].seen = {"state": "ready", "version": "0.1.6", "error": None}
        self.assertEqual(trays[0].update_ready(), "0.1.6")
        self.assertIs(trays[0].on_restart, made[0].restart)
        stop.set()
        thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result["run"][0], 0)
        self.assertEqual(made[0].folder, self.store.path.parent)
        self.assertEqual(made[0].moments, [("start", True), ("close", True), ("wait", 60, True)])
        self.assertFalse(self.run_file.exists())

    def test_main_spawns_nothing_when_the_install_ends_inside_the_join_after_a_quit(self):
        # Mutation: the restart after «Actualizar»'s install blind to the close. Red: main restarts after the quit.
        update = support.module("update")
        made, spawned, hold = [], [], threading.Event()
        self.addCleanup(hold.set)

        class Held(update.Updater):
            def wait(self, timeout):  # «Actualizar»'s install ends inside main's join
                hold.set()
                done = super().wait(timeout)
                for thread in [thread for thread in threading.enumerate() if thread.name == "update-install"]:
                    thread.join(5)
                return done

        def install(version):
            hold.wait(10)
            return True, ""

        def updater(version, mode, restart, folder=None, made=made):
            made.append(Held(version, "notify", check=lambda: "0.1.6", install=install, restart=restart,
                             clock=lambda seconds: True, log=lambda line: None, folder=folder))
            return made[-1]

        stop = threading.Event()
        self.addCleanup(stop.set)  # a red never leaves the run serving
        # The offer «0.1.6» is newer than the running copy whatever pendify is installed on this PC (review
        # MAJOR 1): the running version is patched, as start_newer does; __main__ reads it when called.
        with unittest.mock.patch.object(entry, "_restart", return_value=0) as restarting, \
                unittest.mock.patch.object(update, "RUNNING_VERSION", "0.1.5"):
            thread, result = self.run_in_thread("--data-dir", str(self.data), "--worker", "http://127.0.0.1:9",
                                                opener=lambda url: True, stop=stop, updater=updater,
                                                spawn=lambda command, **options: spawned.append(command))
            self.assertTrue(self.wait_for_the_page())
            made[0].round()
            self.assertTrue(made[0].request_install())  # «Actualizar», then the quit while pip runs
            stop.set()
            thread.join(15)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result["run"][0], 0)
        self.assertEqual(made[0].snapshot()["state"], "ready")  # installed: it applies at the next start
        restarting.assert_not_called()
        self.assertEqual(spawned, [])

    def test_a_quit_while_the_tick_is_held_in_a_check_marks_the_run_file_before_the_tick_returns(self):
        # Mutation: the page's quit only sets the stop. Red: the record still reads not closing while the tick
        # is held in a slow check on a PC not linked and the page already serves the stopped page.
        held, release = threading.Event(), threading.Event()
        fake = self.fake(lambda path, body: (held.set(), release.wait(10), (200, {"linkId": LINK_ID}))[2])
        self.addCleanup(release.set)  # runs before the fake closes: a red never leaves its handler held
        seen, stop = {}, threading.Event()

        def request(port, method, path, body=None):
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                headers = {"Host": f"127.0.0.1:{port}", "Accept-Language": "en"}
                if body is not None:
                    headers["Content-Type"] = "application/x-www-form-urlencoded"
                connection.request(method, path, body=body, headers=headers)
                response = connection.getresponse()
                return response.status, response.read().decode("utf-8")
            finally:
                connection.close()

        def opener(url):  # the browser: its first fetch makes the page open, so the first tick checks
            seen["port"] = int(url.split(":")[2].strip("/"))
            request(seen["port"], "GET", "/state")
            seen["token"] = QUIT_TOKEN.search(request(seen["port"], "GET", "/")[1]).group(1)
            return True

        thread, result = self.run_in_thread("--data-dir", str(self.data), "--worker", fake.base, opener=opener,
                                            stop=stop)
        self.assertTrue(held.wait(5))  # the tick is inside its check
        status = request(seen["port"], "POST", "/quit", urllib.parse.urlencode({"token": seen["token"]}))[0]
        stopped = stop.wait(5)  # the quit's callable sets the stop last, so its mark is written by now
        record = self.read_run()
        release.set()
        thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual((status, stopped, published(record)), (200, True, {"pid": os.getpid(), "port": seen["port"],
                                                                            "version": update.RUNNING_VERSION,
                                                                            "closing": True}))
        self.assertEqual(result["run"][0], 0)
        self.assertFalse(self.run_file.exists())  # released at the end, as before

    def running_holder(self, **fields):
        """A copy running beside this start, not closing: alive (the process that started this test) unless `pid`
        says another, its page on CLOSING_PORT unless `port` says another, with the record's other `fields`."""
        self.run_file.parent.mkdir(parents=True, exist_ok=True)
        record = {"pid": os.getppid(), "port": CLOSING_PORT, **fields}
        self.run_file.write_text(json.dumps(record), encoding="utf-8")
        return record

    def holder_page(self, status, release=None):
        holder_page = FakeHolderPage(status, release)
        self.addCleanup(holder_page.close)
        return holder_page

    def start_newer(self, **kwargs):
        """A start of a copy running NEWER that ends at its first tick; its code, output and error, and the pages
        it opened."""
        opened, stop = [], threading.Event()
        stop.set()
        with unittest.mock.patch.object(update, "RUNNING_VERSION", NEWER):
            result = self.run_main("--data-dir", str(self.data), "--worker", "http://127.0.0.1:9",
                                   opener=lambda url: opened.append(url) or True, stop=stop, **kwargs)
        return result, opened

    def test_a_newer_copy_replaces_a_running_older_one_through_its_replace_route_and_opens_its_own_page(self):
        # Mutation: the version compare turned, an older holder kept. Red: no replace posted, the holder's page
        # opened with the already-running line.
        holder_page = self.holder_page(202, release=self.run_file.unlink)
        self.running_holder(port=holder_page.port, version=OLDER, secret=RUN_SECRET)
        (code, out, err), opened = self.start_newer()
        self.assertEqual(holder_page.posts, [("/replace", {"secret": [RUN_SECRET]})])
        served = PAGE_LINE.search(out)
        self.assertEqual((code, err, served is not None), (0, "", True), out)
        self.assertEqual(out, f"Se reemplazó la copia anterior ({OLDER}) por esta ({NEWER}).\n" + served.group(0))
        self.assertEqual(opened, [served.group(1)])
        self.assertFalse(self.run_file.exists())  # its own run file, released at its own stop

    def test_a_newer_copy_terminates_an_older_holder_that_has_no_secret_and_takes_the_file(self):
        # Mutation: a holder with no secret kept, as before. Red: nothing ended, the holder's page opened.
        # Mutation: the holder ended only when its record has no secret (review MINOR 2). Red: after its page's 403,
        # nothing ended.
        # The holder: a child that ends by itself once its input closes, so no process is terminated by the test.
        for road in ("no secret in its record", "its page answered 403"):
            with self.subTest(road=road):
                holder = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
                self.addCleanup(holder.wait, 30)
                self.addCleanup(holder.stdin.close)
                holder_page, fields, posted, old = None, {}, [], "desconocida"  # an older copy's record: pid, port
                if road == "its page answered 403":
                    holder_page = self.holder_page(403)
                    fields = {"port": holder_page.port, "version": OLDER, "secret": RUN_SECRET, "started": STARTED}
                    posted, old = [("/replace", {"secret": [RUN_SECRET]})], OLDER
                self.running_holder(pid=holder.pid, **fields)
                ended, clock = [], FakeClock()

                def terminate(*args, holder=holder):  # the seam: the holder's input closed, it ends, its file stale
                    ended.append(args)
                    holder.stdin.close()
                    holder.wait(30)
                    return "ended"

                (code, out, err), opened = self.start_newer(clock=clock.clock, sleep=clock.sleep, terminate=terminate)
                self.assertEqual(ended, [(holder.pid, fields.get("started"), self.run_file)])
                self.assertEqual(holder_page.posts if holder_page else [], posted)
                served = PAGE_LINE.search(out)
                self.assertEqual((code, err, served is not None), (0, "", True), out)
                self.assertEqual(out, f"Se reemplazó la copia anterior ({old}) por esta ({NEWER}).\n" + served.group(0))
                self.assertEqual(opened, [served.group(1)])
                self.assertFalse(self.run_file.exists())

    def test_a_same_version_second_start_opens_the_holders_page_as_before(self):
        # Mutation: the compare as at least as new. Red: the same version's replace route posted.
        for name, version in (("the same version", NEWER), ("a newer holder", NEWEST)):
            with self.subTest(holder=name):
                holder_page = self.holder_page(202)
                record = self.running_holder(port=holder_page.port, version=version, secret=RUN_SECRET)
                clock = FakeClock()
                result, opened = self.start_newer(clock=clock.clock, sleep=clock.sleep)
                self.assertEqual((result, opened), ((0, entry.ALREADY_RUNNING_LINE + "\n", ""),
                                                    [f"http://127.0.0.1:{holder_page.port}/"]))
                self.assertEqual((holder_page.posts, self.read_run()), ([], record))

    def test_a_replace_that_leaves_the_holder_alive_ends_on_the_already_running_line(self):
        # Mutation: the wait bounded by REREAD_SECONDS. Red: the already-running line before CLOSING_BOUND.
        # Mutation: the holder ended by its pid after its page's 202 as well. Red: a pid ended on that road.
        for road in ("its page answered", "ended by its pid"):
            with self.subTest(road=road):
                holder_page = self.holder_page(202)  # answers, and never lets its file go
                fields = {"port": holder_page.port, "version": OLDER, "secret": RUN_SECRET}
                record = self.running_holder(**(fields if road == "its page answered" else {}))
                clock, ended = FakeClock(), []
                result, opened = self.start_newer(clock=clock.clock, sleep=clock.sleep,
                                                  terminate=lambda *args: ended.append(args) or "ended")
                self.assertEqual((result, opened), ((0, entry.ALREADY_RUNNING_LINE + "\n", ""),
                                                    [f"http://127.0.0.1:{record['port']}/"]))
                posted = [("/replace", {"secret": [RUN_SECRET]})] if road == "its page answered" else []
                asked = [] if posted else [(os.getppid(), None, self.run_file)]
                self.assertEqual((holder_page.posts, ended), (posted, asked))
                self.assertGreaterEqual(clock.now, CLOSING_BOUND)
                self.assertLess(clock.now, CLOSING_BOUND + 2 * runfile.REREAD_STEP)
                self.assertEqual(self.read_run(), record)

    def test_a_reused_pid_is_never_ended_and_the_stale_file_is_taken(self):
        # Mutation: not-ours read as ended, the file waited for. Red: the already-running line, the dead page opened.
        # The record: an older copy's left by a shutdown, its pid another process's now (this test's parent), its
        # page gone; terminate, faked, answers that the pid is not the holder's, so nothing is ended.
        self.running_holder(version=OLDER, secret=RUN_SECRET, started=STARTED)
        asked, clock = [], FakeClock()
        (code, out, err), opened = self.start_newer(clock=clock.clock, sleep=clock.sleep,
                                                    terminate=lambda *args: asked.append(args) or "not-ours")
        self.assertEqual(asked, [(os.getppid(), STARTED, self.run_file)])
        served = PAGE_LINE.search(out)
        self.assertEqual((code, err, served is not None), (0, "", True), out)
        self.assertEqual(out, f"Se reemplazó la copia anterior ({OLDER}) por esta ({NEWER}).\n" + served.group(0))
        self.assertEqual(opened, [served.group(1)])
        self.assertFalse(self.run_file.exists())  # its own run file, released at its own stop

    @unittest.skipIf(os.name != "nt", READ_ONLY_WINDOWS_ONLY)
    def test_a_not_ours_holder_on_a_read_only_record_ends_on_the_claim_failed_line(self):
        # Mutation: evict answers False on the refused remove, as round 3 did. Red: the record read as a live holder
        # by its pid, the already-running line, exit 0 and the record's dead page opened.
        self.running_holder(version=OLDER, secret=RUN_SECRET, started=STARTED)
        before = self.run_file.read_text(encoding="utf-8")
        os.chmod(self.run_file, stat.S_IREAD)  # the read-only attribute: the move aside passes, the remove is refused
        self.addCleanup(os.chmod, self.run_file, stat.S_IREAD | stat.S_IWRITE)
        asked, clock = [], FakeClock()
        (code, out, err), opened = self.start_newer(clock=clock.clock, sleep=clock.sleep,
                                                    terminate=lambda *args: asked.append(args) or "not-ours")
        self.assertEqual((code, out, err), (1, entry.CLAIM_FAILED_LINE.format(path=self.run_file) + "\n", ""))
        self.assertEqual((asked, opened), ([(os.getppid(), STARTED, self.run_file)], []))
        self.assertEqual(self.run_file.read_text(encoding="utf-8"), before)  # back under its name, as it was

    def test_a_refused_terminate_waits_then_takes_the_file_once_the_holder_is_gone(self):
        # Mutation: a refused terminate ends on the snapshot, as before. Red: the already-running line, the dead page
        # opened.
        holder = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
        self.addCleanup(holder.wait, 30)
        self.addCleanup(holder.stdin.close)
        self.running_holder(pid=holder.pid)  # an older copy's record: no version, no secret, no start time
        asked = []

        def terminate(*args):  # refused, while the holder dies under another start's terminate
            asked.append(args)
            holder.stdin.close()
            holder.wait(30)
            return runfile.Answer("refused", PermissionError(13, "access denied"))

        clock = FakeClock()
        (code, out, err), opened = self.start_newer(clock=clock.clock, sleep=clock.sleep, terminate=terminate)
        self.assertEqual(asked, [(holder.pid, None, self.run_file)])
        served = PAGE_LINE.search(out)
        self.assertEqual((code, err, served is not None), (0, "", True), out)
        self.assertEqual(out, "No se pudo cerrar la copia anterior: access denied\n" + served.group(0))
        self.assertEqual(opened, [served.group(1)])
        self.assertFalse(self.run_file.exists())

    def test_a_refused_terminate_that_leaves_the_holder_ends_on_the_already_running_line_the_reason_printed(self):
        # Mutation: no wait after a refused terminate. Red: the already-running line before CLOSING_BOUND.
        # Mutation: the snapshot returned when wait_released is False. Red: the snapshot's port opened, not the one
        # the holder re-published during the wait.
        lines = {"es": "No se pudo cerrar la copia anterior: access denied",
                 "en": "The older copy could not be closed: access denied"}
        for lang, line in lines.items():
            with self.subTest(lang=lang):
                if lang == "en":
                    self.store.set_typed(LINK_ID, SECRET)  # a linked PC, whose config file keeps the choice
                    self.store.set_lang("en")  # the kept choice, read with no page and no browser
                self.running_holder()  # an older copy's record, alive (this test's parent): never ended
                moved = CLOSING_PORT + 1  # the port the holder re-publishes during the wait, its pid the same
                asked, clock = [], FakeClock(lambda: self.running_holder(port=moved))
                refused = runfile.Answer("refused", PermissionError(13, "access denied"))
                result, opened = self.start_newer(clock=clock.clock, sleep=clock.sleep,
                                                  terminate=lambda *args: asked.append(args) or refused)
                self.assertEqual(result, (0, f"{line}\n{entry.ALREADY_RUNNING_LINE}\n", ""))
                self.assertEqual((opened, asked), ([f"http://127.0.0.1:{moved}/"],
                                                   [(os.getppid(), None, self.run_file)]))
                self.assertGreaterEqual(clock.now, CLOSING_BOUND)
                self.assertLess(clock.now, CLOSING_BOUND + 2 * runfile.REREAD_STEP)
                self.assertEqual(self.read_run(), {"pid": os.getppid(), "port": moved})


if __name__ == "__main__":
    unittest.main()
