"""在临时目录中用真实 flock 校验 run.sh。进程列表和所有信号均使用替身。"""

import fcntl
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OWNER, WORKER, READER, OTHER = "8000001", "8000002", "8000003", "8000004"

# 用 BASH_ENV 替代进程查询和 kill，不向任何进程发信号。
# 测试进程把它持有的锁通过高位 fd 传给替身，收到预定的信号后模拟旧进程退出。
STUBS = r"""
release_test_lock() {
  "$PYTHON" -c 'import os, fcntl; fcntl.flock(int(os.environ["TEST_FD"]), fcntl.LOCK_UN)'
}
lsof() {
  echo "$*" >> scan
  if [ "$RELEASE" = scan ]; then release_test_lock; fi
  cat holders
}
ps() {
  while [ "$#" -gt 1 ]; do
    if [ "$1" = -p ]; then
      if [[ "$*" = *"-o comm=" ]]; then cat "comm.$2"; return; fi
      if [ -e signals ] && [ -f "later.$2" ]; then cat "later.$2"; else cat "ps.$2"; fi
      return
    fi
    shift
  done
  return 1
}
pgrep() {
  echo "$*" >> pgrep-args
  cat children
}
kill() {
  echo "$*" >> signals
  if [ "$1" = "$RELEASE" ]; then release_test_lock; fi
}
sleep() { :; }
"""


class RunLockTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="测试 local rss ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        shutil.copy(ROOT / "run.sh", self.root)
        (self.root / "stubs").write_text(STUBS)
        package = self.root / "localrss"
        package.mkdir()
        (package / "__init__.py").touch()
        (package / "cli.py").write_text(
            "def check_refresh_request(args):\n"
            "    with open('preflight', 'a') as f: print(' '.join(args), file=f)\n"
            "    return 2 if 'missing' in args else 0\n"
        )
        (self.root / "rss.py").write_text(
            "import fcntl, os, sys\n"
            "if '--clean' in sys.argv: assert 'LOCAL_RSS_WEBBRIDGE_BIN' not in os.environ\n"
            "lock = os.path.join(os.getenv('LOCAL_RSS_LOCK_DIR', 'state/.locks'), 'refresh.lock')\n"
            "with open(lock, 'rb') as other:\n"
            "    try: fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "    except BlockingIOError: pass\n"
            "    else: raise RuntimeError('refresh ran without a lock')\n"
            "try: gate = os.fstat(8)\n"
            "except OSError: pass\n"
            "else: assert not os.path.samestat(gate, os.stat(lock + '.gate'))\n"
            "with open('calls', 'a') as log: print(os.environ['LOCAL_RSS_SCHEDULED'], file=log)\n"
        )
        self.lock = self.root / "state/.locks/refresh.lock"
        self.lock.parent.mkdir(parents=True)
        self.lock.write_text(f"{OWNER}\n0\n")
        self.holders = self.root / "holders"
        self.holders.write_text(f"{OWNER}\n{READER}\n{OTHER}\n{WORKER}\n{WORKER}\n")
        (self.root / f"ps.{OWNER}").write_text("/bin/bash ./run.sh")
        (self.root / f"ps.{READER}").write_text(f"{OWNER} editor {self.root}/rss.py")
        (self.root / f"ps.{OTHER}").write_text(f"{OWNER} python3 /different/project/rss.py")
        interpreter = "/example/Python Tools/Python"
        (self.root / f"ps.{WORKER}").write_text(f"{OWNER} {interpreter} {self.root}/rss.py --force")
        (self.root / f"comm.{WORKER}").write_text(interpreter)
        self.fd = None

    def hold(self, path=None):
        with (path or self.lock).open("r+") as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.fd = fcntl.fcntl(f, fcntl.F_DUPFD, 20)
        self.addCleanup(os.close, self.fd)

    def invoke(self, *args, manual=True, release="-TERM", expected=0, python=sys.executable,
               tempdir=None, lock_dir=None):
        env = dict(HOME=str(self.root), TMPDIR=str(tempdir or self.root), PATH=os.defpath, PYTHON=str(python),
                   LOCAL_RSS_TAKEOVER=str(int(manual)), pm_id="5", BASH_ENV=str(self.root / "stubs"),
                   LOCAL_RSS_WEBBRIDGE_BIN="/inherited/bridge", TEST_FD=str(self.fd), RELEASE=release)
        if lock_dir:
            env["LOCAL_RSS_LOCK_DIR"] = str(lock_dir)
        if sys.platform == "darwin":
            env["LC_ALL"] = "en_US.UTF-8"
        result = subprocess.run(
            ["/bin/bash", "./run.sh", *args], cwd=self.root, env=env,
            pass_fds=(self.fd,) if self.fd is not None else (),
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result

    def lines(self, name):
        path = self.root / name
        return path.read_text().splitlines() if path.exists() else []

    def test_missing_interpreter_is_not_a_lock_collision(self):
        self.invoke(python=self.root / "missing", expected=127)
        wrapper = self.root / "broken-python"
        wrapper.write_text("#!/bin/sh\nexit 75\n")
        wrapper.chmod(0o700)
        self.invoke(python=wrapper, expected=75)
        self.invoke(python="/usr/bin/true", expected=1)
        self.assertEqual(self.lines("scan"), [])
        self.assertEqual(self.lines("signals"), [])
        self.assertEqual(self.lock.read_text(), f"{OWNER}\n0\n")

    def test_linked_lock_never_overwrites_target(self):
        target = self.root / "important"
        target.write_text("preserve me")
        self.lock.unlink()
        self.lock.symlink_to(target)
        self.invoke(expected=1)
        self.lock.unlink()
        os.link(target, self.lock)
        self.invoke(expected=1)
        self.assertEqual(target.read_text(), "preserve me")
        self.assertEqual(self.lines("calls"), [])

    def test_corrupt_time_does_not_prevent_schedule(self):
        self.lock.write_text(f"{OWNER}\n00089\n")
        start = int(time.time())
        self.invoke(manual=False)
        self.invoke(manual=False)
        self.assertEqual(self.lines("calls"), ["1"])
        self.assertTrue(start <= int(self.lock.read_text().splitlines()[1]) <= time.time())

    def test_simultaneous_scheduled_triggers_run_once(self):
        with ThreadPoolExecutor(max_workers=6) as workers:
            futures = [workers.submit(self.invoke, manual=False) for _ in range(8)]
            for future in futures:
                future.result()
        self.assertEqual(self.lines("calls"), ["1"])
        self.assertEqual(self.lines("signals"), [])

    def test_different_tmpdirs_share_schedule_and_takeover_lock(self):
        alternate = self.root / "scheduler"
        alternate.mkdir()
        self.invoke(manual=False)
        self.invoke(manual=False, tempdir=alternate)
        self.assertEqual(self.lines("calls"), ["1"])
        self.lock.write_text(f"{OWNER}\n0\n")
        self.hold()
        self.invoke(tempdir=alternate)
        self.assertEqual(self.lines("signals"), [f"-TERM {WORKER}"])
        self.assertEqual(self.lines("calls"), ["1", "0"])

    def test_upgrade_does_not_race_live_legacy_worker(self):
        self.lock.unlink()
        old = self.root / "local-rss-run.lock"
        old.write_text(f"{OWNER}\n0\n")
        self.hold(old)
        self.invoke(manual=False)
        self.invoke(expected=1)
        self.assertEqual(self.lines("signals"), [])
        self.assertEqual(self.lines("calls"), [])
        fcntl.flock(self.fd, fcntl.LOCK_UN)
        self.invoke(manual=False)
        self.assertEqual(self.lines("calls"), ["1"])
        self.assertEqual(old.read_text(), f"{OWNER}\n0\n")

    def test_custom_lock_directory_and_cooldown_migration(self):
        directory = self.root / "other locks"
        old = self.root / "local-rss-run.lock"
        old.write_text(f"{OWNER}\n{int(time.time())}\n")
        self.invoke(manual=False, lock_dir=directory)
        self.assertEqual(self.lines("calls"), [])
        self.invoke(lock_dir=directory)
        self.invoke(manual=False, lock_dir=directory)
        self.assertEqual(self.lines("calls"), ["0"])
        self.assertTrue((directory / "refresh.lock").is_file())
        self.assertEqual(self.lock.read_text(), f"{OWNER}\n0\n")

    def test_waiting_takeover_already_has_gate(self):
        gate = self.lock.with_suffix(".lock.gate")
        gate.touch()
        self.hold(gate)
        self.invoke()
        self.assertEqual(self.lines("scan"), [])
        self.assertEqual(self.lines("signals"), [])
        self.assertEqual(self.lines("calls"), [])

    def test_scheduled_trigger_skips_and_manual_signals_worker_once(self):
        self.hold()
        self.invoke(manual=False)
        self.assertEqual(self.lines("signals"), [])
        self.assertEqual(self.lines("calls"), [])
        self.invoke()
        self.assertEqual(self.lines("signals"), [f"-TERM {WORKER}"])
        self.assertEqual(self.lines("calls"), ["0"])
        self.assertEqual(self.lines("pgrep-args"), [])

    def test_invalid_manual_request_cannot_stop_a_valid_refresh(self):
        self.hold()
        self.invoke("--force", "-c", "demo.yaml", "missing", expected=2)
        self.assertEqual(self.lines("signals"), [])
        self.assertEqual(self.lines("calls"), [])
        self.assertEqual(self.lines("preflight"), ["--force -c demo.yaml missing"])
        self.assertEqual(self.lock.read_text(), f"{OWNER}\n0\n")
        self.invoke("-c", "demo.yaml", "source")
        self.assertEqual(self.lines("signals"), [f"-TERM {WORKER}"])

    def test_uncontended_lock_skips_extra_preflight_process(self):
        self.invoke("--force", "source")
        self.assertEqual(self.lines("calls"), ["0"])
        self.assertEqual(self.lines("preflight"), [])

    def test_unrelated_holders_and_malformed_pids_are_ignored(self):
        self.hold()
        self.holders.write_text(f"-1\n0\n1\n{READER}\n{OTHER}\n{WORKER}\n")
        (self.root / f"ps.{WORKER}").write_text(f"1234 python3 {self.root}/rss.py")
        self.invoke(manual=False)
        self.invoke(expected=1)
        self.assertEqual(self.lines("signals"), [])
        self.assertEqual(self.lines("calls"), [])

    def test_orphan_worker_still_holds_the_lock(self):
        self.hold()
        (self.root / f"ps.{OWNER}").unlink()
        command = f"1 python3.14 {self.root}/rss.py"
        (self.root / f"comm.{WORKER}").write_text("python3.14")
        (self.root / f"ps.{WORKER}").write_text(command + " --clean")
        self.invoke(expected=1)
        self.assertEqual(self.lines("signals"), [])
        (self.root / f"ps.{WORKER}").write_text(command)
        self.invoke()
        self.assertEqual(self.lines("signals"), [f"-TERM {WORKER}"])

    def test_python_in_another_commands_arguments_is_not_the_worker(self):
        self.hold()
        (self.root / f"ps.{OWNER}").unlink()
        for comm, command in [
            ("/usr/bin/watch", "/usr/bin/watch /tools/python3"),
            ("/usr/bin/watch", "/tools/python3"),
            ("python3", "python3 watcher.py /tools/python3"),
        ]:
            with self.subTest(command=command):
                (self.root / f"ps.{WORKER}").write_text(f"1 {command} {self.root}/rss.py")
                (self.root / f"comm.{WORKER}").write_text(comm)
                self.invoke(expected=1)
        self.assertEqual(self.lines("signals"), [])
        self.assertEqual(self.lines("calls"), [])

    def test_clean_uses_lock_without_taking_over_or_starting_daemon(self):
        self.invoke("--clean", manual=False)
        self.assertEqual(self.lines("calls"), ["0"])
        self.hold()
        self.invoke("--clean", manual=False)
        self.invoke("-c", "test.yaml", "--clean")
        self.invoke("--status")
        self.invoke("--limit=2")
        self.invoke("--json")
        self.invoke("--grep", "important")
        self.assertEqual(self.lines("calls"), ["0"])
        self.assertEqual(self.lines("scan"), [])
        self.assertEqual(self.lines("signals"), [])

    def test_missing_lsof_falls_back_to_verified_direct_child(self):
        self.hold()
        self.holders.unlink()
        (self.root / "children").write_text(f"{READER}\n{WORKER}\n")
        for shell in ("editor ./run.sh", "/bin/bash /elsewhere/run.sh"):
            (self.root / f"ps.{OWNER}").write_text(shell)
            self.invoke(expected=1)
        self.assertEqual(self.lines("pgrep-args"), [])
        self.assertEqual(self.lines("signals"), [])
        (self.root / f"ps.{OWNER}").write_text(f"/bin/bash {self.root}/run.sh --force")
        self.invoke()
        self.assertEqual(self.lines("pgrep-args"), [f"-P {OWNER}"])
        self.assertEqual(self.lines("signals"), [f"-TERM {WORKER}"])

    def test_open_fd_does_not_override_wrong_parent_or_maintenance_owner(self):
        self.hold()
        for shell in ("editor ./run.sh", "/bin/bash /elsewhere/run.sh",
                      "/bin/bash -c ./run.sh", "/bin/bash ./run.sh --clean"):
            with self.subTest(shell=shell):
                (self.root / f"ps.{OWNER}").write_text(shell)
                self.invoke(expected=1)
        self.assertEqual(self.lines("signals"), [])
        self.assertEqual(self.lines("calls"), [])

    def test_queries_and_cleanup_are_not_refresh_targets(self):
        self.hold()
        self.holders.write_text(WORKER + "\n")
        (self.root / f"comm.{WORKER}").write_text("python3")
        for mode in ("-h", "--help", "--check", "--list", "--list-types", "--status --json",
                     "--clean", "--ping", "--archive-stats", "--archive-dump=source"):
            with self.subTest(mode=mode):
                (self.root / f"ps.{WORKER}").write_text(
                    f"{OWNER} python3 {self.root}/rss.py -c custom.yaml {mode}"
                )
                self.invoke(expected=1)
        self.assertEqual(self.lines("signals"), [])
        self.assertEqual(self.lines("calls"), [])

    def test_no_parent_and_no_lsof_never_searches_pid_one(self):
        self.hold()
        self.holders.unlink()
        (self.root / f"ps.{OWNER}").unlink()
        self.invoke(expected=1)
        self.assertEqual(self.lines("pgrep-args"), [])
        self.assertEqual(self.lines("signals"), [])

    def test_reclaim_known_old_daemon_only(self):
        self.hold()
        (self.root / f"ps.{OWNER}").unlink()
        daemon = f"{self.root}/.kimi-webbridge/bin/kimi-webbridge run"
        (self.root / f"ps.{WORKER}").write_text(f"1 editor {daemon}")
        self.invoke(manual=False)
        self.assertEqual(self.lines("signals"), [])
        (self.root / f"ps.{WORKER}").write_text(f"1 {daemon}")
        self.invoke(manual=False)
        self.assertEqual(self.lines("signals"), [f"-TERM {WORKER}"])
        self.assertEqual(self.lines("calls"), ["1"])

    def test_owner_finished_during_lookup(self):
        self.hold()
        self.invoke(release="scan")
        self.assertEqual(self.lines("signals"), [])
        self.assertEqual(self.lines("calls"), ["0"])

    def test_timeout_revalidates_before_escalation(self):
        self.hold()
        self.invoke(release="-KILL")
        self.assertEqual(self.lines("signals"), [f"-TERM {WORKER}", f"-KILL {WORKER}"])
        self.assertEqual(self.lines("calls"), ["0"])

    def test_timeout_never_kills_a_replacement_process(self):
        self.hold()
        (self.root / f"later.{WORKER}").write_text("1 unrelated")
        self.invoke(release="-KILL", expected=1)
        self.assertEqual(self.lines("signals"), [f"-TERM {WORKER}"])
        self.assertEqual(self.lines("calls"), [])
