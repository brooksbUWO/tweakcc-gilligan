#!/usr/bin/env python3
"""Tests for install.publish_stage and the generated external apply script.

publish_stage commits the dev clone's uncommitted work with the user's message
and pushes the tracked branch, so the runtime clone that --prepare syncs from
GitHub holds the work. The external script runs publish, then prepare (the
in-session replay that is the dry run), pauses, then applies and verifies.

The fixture is a bare "origin" plus a clone. stdlib unittest only.
Run: python -m unittest -v test_publish_stage
"""

import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import install  # noqa: E402  (import is side-effect free: constants only)


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True,
                                   stderr=subprocess.STDOUT).strip()


class Fixture:
    def __init__(self, tmp, branch="master"):
        self.tmp = pathlib.Path(tmp)
        self.origin = self.tmp / "origin.git"
        self.dev = self.tmp / "dev"
        subprocess.check_call(["git", "init", "-q", "--bare", "-b", branch, str(self.origin)])
        subprocess.check_call(["git", "clone", "-q", str(self.origin), str(self.dev)],
                              stderr=subprocess.DEVNULL)
        git(self.dev, "config", "user.email", "t@example.invalid")
        git(self.dev, "config", "user.name", "t")
        git(self.dev, "checkout", "-q", "-b", branch)
        (self.dev / "a.txt").write_text("one\n", encoding="utf-8")
        git(self.dev, "add", "-A")
        git(self.dev, "commit", "-q", "-m", "init")
        git(self.dev, "push", "-q", "origin", branch)
        self.url = str(self.origin)

    def publish(self, message):
        return install.publish_stage(str(self.dev), message, expected_url=self.url, branch="master")


class PublishStage(unittest.TestCase):
    def test_dirty_with_message_commits_and_pushes(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Fixture(tmp)
            (f.dev / "a.txt").write_text("two\n", encoding="utf-8")
            sha = f.publish("feat(rules): blank the classifier texts")
            self.assertEqual(git(f.dev, "status", "--porcelain"), "")
            self.assertEqual(git(f.origin, "rev-parse", "master"), sha)
            body = git(f.dev, "log", "-1", "--format=%B")
            self.assertEqual(body, "feat(rules): blank the classifier texts")
            self.assertNotIn("Co-Authored-By", body)

    def test_dirty_without_message_dies_and_commits_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Fixture(tmp)
            before = git(f.dev, "rev-parse", "HEAD")
            (f.dev / "a.txt").write_text("two\n", encoding="utf-8")
            with self.assertRaises(SystemExit):
                f.publish("   ")
            self.assertEqual(git(f.dev, "rev-parse", "HEAD"), before)

    def test_clean_and_ahead_pushes(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Fixture(tmp)
            (f.dev / "b.txt").write_text("b\n", encoding="utf-8")
            git(f.dev, "add", "-A")
            git(f.dev, "commit", "-q", "-m", "local only")
            local = git(f.dev, "rev-parse", "HEAD")
            self.assertNotEqual(git(f.origin, "rev-parse", "master"), local)
            sha = f.publish("")
            self.assertEqual(sha, local)
            self.assertEqual(git(f.origin, "rev-parse", "master"), local)

    def test_push_url_other_than_the_install_source_dies(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Fixture(tmp)
            elsewhere = f.tmp / "elsewhere.git"
            subprocess.check_call(["git", "init", "-q", "--bare", "-b", "master", str(elsewhere)])
            git(f.dev, "config", "remote.origin.pushurl", str(elsewhere))
            (f.dev / "b.txt").write_text("b\n", encoding="utf-8")
            git(f.dev, "add", "-A")
            git(f.dev, "commit", "-q", "-m", "local only")
            with self.assertRaises(SystemExit):
                f.publish("")
            with self.assertRaises(subprocess.CalledProcessError):
                git(elsewhere, "rev-parse", "--verify", "master")

    def test_push_refspec_config_cannot_redirect_the_branch(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Fixture(tmp)
            git(f.dev, "config", "remote.origin.push", "refs/heads/master:refs/heads/release")
            (f.dev / "b.txt").write_text("b\n", encoding="utf-8")
            git(f.dev, "add", "-A")
            git(f.dev, "commit", "-q", "-m", "local only")
            local = git(f.dev, "rev-parse", "HEAD")
            f.publish("")
            self.assertEqual(git(f.origin, "rev-parse", "master"), local)
            with self.assertRaises(subprocess.CalledProcessError):
                git(f.origin, "rev-parse", "--verify", "release")

    def test_stale_tracking_ref_cannot_hide_a_remote_advance(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Fixture(tmp)
            git(f.dev, "config", "remote.origin.fetch", "+refs/heads/other:refs/remotes/origin/other")
            other = f.tmp / "other"
            subprocess.check_call(["git", "clone", "-q", str(f.origin), str(other)],
                                  stderr=subprocess.DEVNULL)
            git(other, "config", "user.email", "o@example.invalid")
            git(other, "config", "user.name", "o")
            (other / "c.txt").write_text("c\n", encoding="utf-8")
            git(other, "add", "-A")
            git(other, "commit", "-q", "-m", "remote only")
            git(other, "push", "-q", "origin", "master")
            with self.assertRaises(SystemExit):
                f.publish("")

    def test_clean_and_level_is_a_no_op(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Fixture(tmp)
            head = git(f.dev, "rev-parse", "HEAD")
            self.assertEqual(f.publish(""), head)

    def test_origin_ahead_dies(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Fixture(tmp)
            other = f.tmp / "other"
            subprocess.check_call(["git", "clone", "-q", str(f.origin), str(other)],
                                  stderr=subprocess.DEVNULL)
            git(other, "config", "user.email", "o@example.invalid")
            git(other, "config", "user.name", "o")
            (other / "c.txt").write_text("c\n", encoding="utf-8")
            git(other, "add", "-A")
            git(other, "commit", "-q", "-m", "remote only")
            git(other, "push", "-q", "origin", "master")
            with self.assertRaises(SystemExit):
                f.publish("")

    def test_wrong_branch_dies(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Fixture(tmp)
            git(f.dev, "checkout", "-q", "-b", "side")
            with self.assertRaises(SystemExit):
                f.publish("")

    def test_wrong_origin_dies(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Fixture(tmp)
            with self.assertRaises(SystemExit):
                install.publish_stage(str(f.dev), "", expected_url="https://example.invalid/x.git",
                                      branch="master")

    def test_no_dev_repo_is_a_skip(self):
        self.assertIsNone(install.publish_stage(None, "", expected_url="unused", branch="master"))


def command_line(lines, needle):
    """Index of the line that RUNS a step (starts with python), not an echo of it."""
    return next(i for i, l in enumerate(lines) if l.startswith(("python", "python3")) and needle in l)


class ExternalScript(unittest.TestCase):
    def test_bat_order_is_publish_prepare_pause_apply_verify(self):
        lines = install.external_script_text("win32", "C:/s/install.py", "C:/s/verify.py", None).splitlines()
        steps = [command_line(lines, k) for k in ("--publish", "--prepare", "--apply", "verify.py")]
        self.assertEqual(steps, sorted(steps))
        self.assertTrue(any(l == "pause" for l in lines[steps[1] + 1:steps[2]]),
                        "a bare pause must sit between the prepare (dry run) and the apply")
        self.assertTrue(any(l.startswith("set /p") for l in lines[:steps[0]]),
                        "the commit message is read before the publish step")

    def test_sh_has_the_same_order(self):
        lines = install.external_script_text("linux", "/s/install.py", "/s/verify.py", None).splitlines()
        steps = [command_line(lines, k) for k in ("--publish", "--prepare", "--apply", "verify.py")]
        self.assertEqual(steps, sorted(steps))
        self.assertTrue(any(l.startswith("read -r") for l in lines[steps[1] + 1:steps[2]]),
                        "a confirmation read must sit between the prepare (dry run) and the apply")

    def test_pinned_target_reaches_the_prepare_line(self):
        text = install.external_script_text("win32", "C:/s/install.py", "C:/s/verify.py", "2.1.321")
        prepare_line = next(l for l in text.splitlines() if "--prepare" in l)
        self.assertIn("--target-version 2.1.321", prepare_line)

    def test_unchanged_script_is_not_rewritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = pathlib.Path(tmp) / "apply-external.bat"
            self.assertTrue(install.write_if_changed(p, "x\n"))
            real_write = pathlib.Path.write_text
            writes = []
            def spy(self_path, *a, **k):
                writes.append(self_path)
                return real_write(self_path, *a, **k)
            with mock.patch.object(pathlib.Path, "write_text", spy):
                self.assertFalse(install.write_if_changed(p, "x\n"))
                self.assertEqual(writes, [], "identical content must not be written")
                self.assertTrue(install.write_if_changed(p, "y\n"))
                self.assertEqual(len(writes), 1)
            self.assertEqual(p.read_text(encoding="utf-8"), "y\n")

    def test_every_step_stops_on_any_nonzero_status(self):
        lines = install.external_script_text("win32", "C:/s/install.py", "C:/s/verify.py", None).splitlines()
        runs = [i for i, l in enumerate(lines) if l.startswith("python")]
        self.assertEqual(len(runs), 4)
        for i in runs:
            self.assertEqual(lines[i + 1], "if %errorlevel% neq 0 (",
                             f"line after {lines[i]!r} must test any nonzero status, including negative codes")
        self.assertFalse(any("errorlevel 1" in l for l in lines))

    def test_script_prepare_never_regenerates_the_running_script(self):
        for platform in ("win32", "linux"):
            text = install.external_script_text(platform, "/s/install.py", "/s/verify.py", None)
            prepare_line = next(l for l in text.splitlines()
                                if l.startswith(("python", "python3")) and "--prepare" in l)
            self.assertIn("--no-external-script", prepare_line)


if __name__ == "__main__":
    unittest.main()
