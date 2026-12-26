#!/usr/bin/env python3
"""Tests for the kanban scratch-workspace reconciler.

Two things this job can get wrong are worse than the leak it exists to fix:
deleting a workspace a live card is still using, and deleting something that is
not a workspace at all. Most of what follows is about those, and about the
narrowing step that keeps the sandbox's own listing from ever widening the
delete set.

Run:  python3 agents/platform/scripts/test_kanban_workspace_gc.py
"""

import contextlib
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.absolute()))

import kanban_workspace_gc as gc
import profile_scaffold  # noqa: E402
import sandbox_exec

SCHEMA = """
CREATE TABLE tasks (
  id TEXT PRIMARY KEY,
  status TEXT,
  workspace_kind TEXT,
  workspace_path TEXT
);
CREATE TABLE task_links (parent_id TEXT, child_id TEXT);
"""


class FakeBoard:
    """A board on disk, with the two paths the sweep resolves through it."""

    def __init__(self, root: Path, slug: str = "default"):
        self.slug = slug
        self.db = root / f"{slug}.db"
        self.workspaces = root / slug / "workspaces"
        self.workspaces.mkdir(parents=True)
        conn = sqlite3.connect(self.db)
        conn.executescript(SCHEMA)
        conn.commit()
        conn.close()

    def add(self, task_id, status, kind="scratch", path=None, make_dir=True):
        target = self.workspaces / task_id if path is None else Path(path)
        if make_dir:
            target.mkdir(parents=True, exist_ok=True)
            (target / "note.txt").write_text("output", encoding="utf-8")
        conn = sqlite3.connect(self.db)
        conn.execute(
            "INSERT INTO tasks (id, status, workspace_kind, workspace_path) "
            "VALUES (?, ?, ?, ?)",
            (task_id, status, kind, str(target)),
        )
        conn.commit()
        conn.close()
        return target

    def link(self, parent_id, child_id):
        conn = sqlite3.connect(self.db)
        conn.execute(
            "INSERT INTO task_links (parent_id, child_id) VALUES (?, ?)",
            (parent_id, child_id),
        )
        conn.commit()
        conn.close()

    def as_module(self):
        """A stand-in for `hermes_cli.kanban_db` covering the three calls used."""
        board, slug = self, self.slug

        class Module:
            @staticmethod
            def list_boards():
                return [{"slug": slug}]

            @staticmethod
            def kanban_db_path(_slug=None):
                return board.db

            @staticmethod
            def workspaces_root(_slug=None):
                return board.workspaces

        return Module


class RemovableTest(unittest.TestCase):
    """What the DB query alone decides, before either filesystem is touched."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.board = FakeBoard(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def removable(self):
        return {p.name for p in gc._removable(self.board.db, self.board.workspaces)}

    def test_terminal_scratch_tasks_are_removable(self):
        for status in ("done", "archived", "failed", "cancelled"):
            self.board.add(f"t_{status[:6].encode().hex()[:8]}", status)
        self.assertEqual(len(self.removable()), 4)

    def test_live_statuses_are_left_alone(self):
        for index, status in enumerate(("todo", "ready", "running", "blocked")):
            self.board.add(f"t_1000000{index}", status)
        self.assertEqual(self.removable(), set())

    def test_blocked_is_not_terminal(self):
        """The status the live install had nine of. A blocked card resumes."""
        self.board.add("t_aaaaaaaa", "blocked")
        self.assertEqual(self.removable(), set())

    def test_worktree_and_dir_workspaces_are_never_removed(self):
        self.board.add("t_bbbbbbbb", "done", kind="worktree")
        self.board.add("t_cccccccc", "done", kind="dir")
        self.assertEqual(self.removable(), set())

    def test_deferred_while_a_child_is_live(self):
        self.board.add("t_dddddddd", "done")
        self.board.add("t_eeeeeeee", "running")
        self.board.link("t_dddddddd", "t_eeeeeeee")
        self.assertEqual(self.removable(), set())

    def test_removable_once_every_child_is_terminal(self):
        self.board.add("t_dddddddd", "done")
        self.board.add("t_eeeeeeee", "failed")
        self.board.link("t_dddddddd", "t_eeeeeeee")
        self.assertEqual(self.removable(), {"t_dddddddd", "t_eeeeeeee"})

    def test_a_path_outside_the_workspaces_root_is_refused(self):
        """The #28818 shape: `scratch` pointing at a real source tree."""
        outside = Path(self.tmp.name) / "src"
        outside.mkdir()
        self.board.add("t_ffffffff", "done", path=outside)
        self.assertEqual(self.removable(), set())
        self.assertTrue(outside.is_dir())

    def test_the_workspaces_root_itself_is_refused(self):
        self.board.add("t_12121212", "done", path=self.board.workspaces)
        self.assertEqual(self.removable(), set())
        self.assertTrue(self.board.workspaces.is_dir())

    def test_a_nested_path_is_refused(self):
        nested = self.board.workspaces / "t_13131313" / "inner"
        self.board.add("t_13131313", "done", path=nested)
        self.assertEqual(self.removable(), set())

    def test_a_name_that_is_not_a_task_id_is_refused(self):
        target = self.board.workspaces / "scratch-notes"
        self.board.add("t_14141414", "done", path=target)
        self.assertEqual(self.removable(), set())
        self.assertTrue(target.is_dir())

    def test_a_null_workspace_path_is_skipped(self):
        conn = sqlite3.connect(self.board.db)
        conn.execute(
            "INSERT INTO tasks (id, status, workspace_kind, workspace_path) "
            "VALUES ('t_15151515', 'done', 'scratch', NULL)"
        )
        conn.commit()
        conn.close()
        self.assertEqual(self.removable(), set())

    def test_the_db_is_opened_read_only(self):
        """The dispatcher writes this file continuously; housekeeping does not."""
        self.board.add("t_16161616", "done")
        with patch.object(gc.sqlite3, "connect", wraps=gc.sqlite3.connect) as spy:
            gc._removable(self.board.db, self.board.workspaces)
        self.assertIn("mode=ro", spy.call_args[0][0])

    def _connect_recorder(self):
        real_connect = sqlite3.connect
        opened = []

        def record(*args, **kwargs):
            conn = real_connect(*args, **kwargs)
            self.addCleanup(conn.close)
            opened.append(conn)
            return conn

        return record, opened

    def test_the_db_connection_is_closed_on_return(self):
        """`with sqlite3.connect(...)` only manages transactions, not close()."""
        self.board.add("t_16161617", "done")
        record, opened = self._connect_recorder()
        with patch.object(gc.sqlite3, "connect", side_effect=record):
            gc._removable(self.board.db, self.board.workspaces)
        self.assertEqual(len(opened), 1)
        with self.assertRaises(sqlite3.ProgrammingError):
            opened[0].execute("SELECT 1")

    def test_the_db_connection_is_closed_on_query_error(self):
        empty_db = Path(self.tmp.name) / "empty.db"
        sqlite3.connect(empty_db).close()
        record, opened = self._connect_recorder()
        with patch.object(gc.sqlite3, "connect", side_effect=record):
            with self.assertRaises(sqlite3.OperationalError):
                gc._removable(empty_db, self.board.workspaces)
        self.assertEqual(len(opened), 1)
        with self.assertRaises(sqlite3.ProgrammingError):
            opened[0].execute("SELECT 1")

    def test_the_db_is_opened_with_explicit_busy_timeout(self):
        self.board.add("t_16161618", "done")
        real_connect = sqlite3.connect
        with patch.object(gc.sqlite3, "connect", wraps=real_connect) as spy:
            gc._removable(self.board.db, self.board.workspaces)
        self.assertTrue(spy.call_args.kwargs.get("uri"))
        self.assertEqual(spy.call_args.kwargs.get("timeout"), gc.BOARD_BUSY_TIMEOUT_SECONDS)


class LocalRemovalTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.board = FakeBoard(Path(self.tmp.name))
        self.sweep = gc.Sweep()

    def tearDown(self):
        self.tmp.cleanup()

    def test_the_tree_goes(self):
        target = self.board.add("t_17171717", "done")
        gc._remove_local(target, self.sweep)
        self.assertFalse(target.exists())
        self.assertEqual(self.sweep.local_removed, ["t_17171717"])

    def test_a_symlink_is_unlinked_and_not_followed(self):
        elsewhere = Path(self.tmp.name) / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "keep.txt").write_text("keep", encoding="utf-8")
        link = self.board.workspaces / "t_18181818"
        link.symlink_to(elsewhere)
        gc._remove_local(link, self.sweep)
        self.assertFalse(link.exists())
        self.assertTrue((elsewhere / "keep.txt").is_file())

    def test_an_absent_path_is_not_reported_as_removed(self):
        gc._remove_local(self.board.workspaces / "t_19191919", self.sweep)
        self.assertEqual(self.sweep.local_removed, [])
        self.assertEqual(self.sweep.warnings, [])


class SandboxTest(unittest.TestCase):
    """The remote half: which login it uses, and what it is allowed to delete."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.board = FakeBoard(Path(self.tmp.name))
        self.calls = []

    def tearDown(self):
        self.tmp.cleanup()

    def fake_run(self, listing="", returncode=0):
        def runner(argv, **kwargs):
            self.calls.append((argv, kwargs))
            out = listing if argv[0] == gc.REMOTE_LS else ""
            return subprocess.CompletedProcess(argv, returncode, out, "")

        return runner

    def sweep(self, listing):
        with patch.object(sandbox_exec, "sandbox_enabled", return_value=True), \
             patch.object(sandbox_exec, "run", side_effect=self.fake_run(listing)):
            return gc.sweep_boards(self.board.as_module())

    def rm_calls(self):
        return [argv for argv, _ in self.calls if argv[0] == gc.REMOTE_RM]

    def test_it_connects_as_the_model_account(self):
        self.board.add("t_20202020", "done")
        self.sweep("t_20202020\n")
        self.assertTrue(self.calls)
        for _argv, kwargs in self.calls:
            self.assertEqual(kwargs["principal"], sandbox_exec.TERMINAL_PRINCIPAL)

    def test_absolute_paths_for_the_remote_binaries(self):
        """A ~/.bashrc cannot shadow either: no slash in a bash function name."""
        self.board.add("t_21212121", "done")
        self.sweep("t_21212121\n")
        for argv, _kwargs in self.calls:
            self.assertTrue(argv[0].startswith("/"), argv)

    def test_only_the_intersection_is_removed(self):
        self.board.add("t_22222222", "done")
        self.board.add("t_23232323", "done")
        self.sweep("t_22222222\n")
        removed = self.rm_calls()[0]
        self.assertIn(str(self.board.workspaces / "t_22222222"), removed)
        self.assertNotIn(str(self.board.workspaces / "t_23232323"), removed)

    def test_a_forged_listing_cannot_widen_the_delete_set(self):
        """The listing comes from the account the model owns. It only narrows."""
        self.board.add("t_24242424", "done")
        self.board.add("t_25252525", "running")
        self.sweep("t_24242424\nt_25252525\n/etc/passwd\n../../opt/data\n")
        removed = self.rm_calls()[0]
        targets = removed[removed.index("--") + 1:]
        self.assertEqual(targets, [str(self.board.workspaces / "t_24242424")])

    def test_no_remote_call_when_nothing_is_removable(self):
        self.board.add("t_26262626", "running")
        self.sweep("t_26262626\n")
        self.assertEqual(self.calls, [])

    def test_no_rm_when_the_sandbox_holds_none_of_them(self):
        self.board.add("t_27272727", "done")
        self.sweep("")
        self.assertEqual(self.rm_calls(), [])

    def test_one_call_for_the_whole_board(self):
        for index in range(5):
            self.board.add(f"t_3000000{index}", "done")
        self.sweep("".join(f"t_3000000{i}\n" for i in range(5)))
        self.assertEqual(len(self.rm_calls()), 1)

    def test_the_local_half_still_runs_with_the_sandbox_off(self):
        target = self.board.add("t_28282828", "done")
        with patch.object(sandbox_exec, "sandbox_enabled", return_value=False), \
             patch.object(sandbox_exec, "run") as remote:
            sweep = gc.sweep_boards(self.board.as_module())
        remote.assert_not_called()
        self.assertFalse(target.exists())
        self.assertEqual(sweep.local_removed, ["t_28282828"])

    def test_an_unreachable_sandbox_is_reported_not_swallowed(self):
        self.board.add("t_29292929", "done")

        def unreachable(argv, **kwargs):
            raise sandbox_exec.SandboxUnavailable("connection refused")

        with patch.object(sandbox_exec, "sandbox_enabled", return_value=True), \
             patch.object(sandbox_exec, "run", side_effect=unreachable):
            sweep = gc.sweep_boards(self.board.as_module())
        self.assertTrue(sweep.warnings)
        self.assertIn("connection refused", sweep.warnings[0])

    def test_a_missing_remote_root_is_quiet(self):
        """A board no card has run on yet is not a fault worth delivering."""
        self.board.add("t_31313131", "done")
        with patch.object(sandbox_exec, "sandbox_enabled", return_value=True), \
             patch.object(sandbox_exec, "run",
                          side_effect=self.fake_run("", returncode=2)):
            sweep = gc.sweep_boards(self.board.as_module())
        self.assertEqual(sweep.warnings, [])
        self.assertEqual(self.rm_calls(), [])

    def test_a_failing_remote_rm_is_reported(self):
        self.board.add("t_32323232", "done")

        def rm_fails(argv, **kwargs):
            self.calls.append((argv, kwargs))
            if argv[0] == gc.REMOTE_LS:
                return subprocess.CompletedProcess(argv, 0, "t_32323232\n", "")
            return subprocess.CompletedProcess(argv, 1, "", "Permission denied")

        with patch.object(sandbox_exec, "sandbox_enabled", return_value=True), \
             patch.object(sandbox_exec, "run", side_effect=rm_fails):
            sweep = gc.sweep_boards(self.board.as_module())
        self.assertTrue(sweep.warnings)
        self.assertIn("Permission denied", sweep.warnings[0])
        self.assertEqual(sweep.remote_removed, [])


class PrincipalTest(unittest.TestCase):
    """`sandbox_exec` keeps the default it had; the override is bounded."""

    def test_the_default_login_is_unchanged(self):
        self.assertEqual(sandbox_exec.SANDBOX_PRINCIPAL, "hermes")

    def test_an_arbitrary_login_is_refused(self):
        config = tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False)
        config.write("terminal:\n  backend: ssh\n  ssh_host: sandbox\n")
        config.close()
        with self.assertRaises(ValueError):
            sandbox_exec.ssh_argv(["true"], path=config.name, principal="root")

    def test_both_sandbox_logins_are_accepted(self):
        config = tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False)
        config.write("terminal:\n  backend: ssh\n  ssh_host: sandbox\n")
        config.close()
        for principal in (sandbox_exec.SANDBOX_PRINCIPAL,
                          sandbox_exec.TERMINAL_PRINCIPAL):
            argv = sandbox_exec.ssh_argv(["true"], path=config.name,
                                         principal=principal)
            self.assertIn(f"{principal}@sandbox", argv)


def _find_output(*rows):
    """`TREE_FIND_FORMAT` output for (path, mtime, size, type) rows."""
    return "".join(f"{n}\t{m}\t{sz}\t{k}\0" for n, m, sz, k in rows)


def _find_supports_printf():
    """Whether the local find is GNU-compatible enough to run the shipped argv (CI's is)."""
    binary = shutil.which("find")
    if not binary:
        return False
    try:
        probe = subprocess.run([binary, "/", "-maxdepth", "0", "-printf", "%P%y"], capture_output=True, text=True)
    except OSError:
        return False
    return probe.returncode == 0


def _local_sandbox(argv, **kwargs):
    """`sandbox_exec.run` that runs the shipped find and rm argv on this machine's tree."""
    binary = shutil.which("find") if argv[0] == gc.REMOTE_FIND else shutil.which("rm")
    return subprocess.run([binary, *argv[1:]], capture_output=True, text=True, errors=kwargs.get("errors"))


class FakeSandbox:
    """`sandbox_exec.run` over a dict of directory -> listing rows.

    A tree listing (`-maxdepth 2`) is composed from the dict: the root's rows,
    then `<home>/<entry>` for every directory row the dict has a listing for.
    Answers the `-P` type check with ``d`` per path unless *linked* names one,
    and records an ``rm`` without removing anything from the tree.
    """

    def __init__(self, tree, fail=None, linked=()):
        self.tree = tree
        self.fail = fail or {}
        self.linked = set(linked)
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        if argv[0] == gc.REMOTE_RM:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[1] == "-P":
            paths = argv[2:argv.index("-maxdepth")]
            kinds = "".join("l\n" if p in self.linked else "d\n" for p in paths)
            return subprocess.CompletedProcess(argv, 0, kinds, "")
        path = argv[1]
        if path in self.fail:
            raise self.fail[path]
        if path not in self.tree:
            return subprocess.CompletedProcess(argv, 1, "", f"find: '{path}': No such file or directory")
        mindepth = int(argv[argv.index("-mindepth") + 1])
        maxdepth = int(argv[argv.index("-maxdepth") + 1])
        rows = []
        for name, mtime, size, kind in self.tree[path]:
            if mindepth <= 1:
                rows.append((name, mtime, size, kind))
            if maxdepth >= 2 and kind == "d":
                rows.extend((f"{name}/{sub[0]}", *sub[1:]) for sub in self.tree.get(f"{path}/{name}", []))
        return subprocess.CompletedProcess(argv, 0, _find_output(*rows), "")


class _HomeFixture(unittest.TestCase):
    """An agent pod with `platform` and `cluster-a`, and a sandbox that also has `cluster-gone`."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "agent"
        self.profiles = self.home / "profiles"
        (self.profiles / "platform").mkdir(parents=True)
        (self.profiles / "cluster-a").mkdir()
        (self.profiles / ".hidden").mkdir()
        self.remote = Path("/sandbox-root")
        rp = self.remote / "profiles"
        def rows(entries):
            return [(n, "1.0", "4096", k) for n, k in sorted(entries.items())]
        self.tree = {
            str(rp): [("platform", "1.0", "1", "d"), ("cluster-a", "1.0", "1", "d"),
                      ("cluster-gone", "1760000000.0", "1", "d"), (".hidden", "1.0", "1", "d"),
                      ("stray-file", "1.0", "1", "f")],
            str(rp / "platform"): rows(gc.PLATFORM_HOME_ENTRIES) + [
                ("dummy-gitops-state", "1760088420.5", "88", "f"),
                ("dummy-git-repo", "1760080140.0", "4096", "d")],
            str(rp / "cluster-a"): rows(gc.CLUSTER_HOME_ENTRIES),
        }

    def tearDown(self):
        self.tmp.cleanup()

    def run_inventory(self, fake):
        with patch.object(sandbox_exec, "run", side_effect=fake):
            return gc.take_inventory(self.profiles, self.remote)


class HomeInventoryTest(_HomeFixture):
    """The #2989 inventory: report what is in a profile home, never touch what is inside."""

    def test_reports_unexpected_entries_and_stale_homes_only(self):
        inv = self.run_inventory(FakeSandbox(self.tree))
        rp = self.remote / "profiles"
        self.assertEqual(
            {h: [r[0] for r in rows] for h, rows in inv.unexpected.items()},
            {str(rp / "platform"): ["dummy-git-repo", "dummy-gitops-state"]},
        )
        # A home the agent pod has no profile for; files and dot-dirs are not homes.
        self.assertEqual([r[0] for r in inv.stale_homes], ["cluster-gone"])
        self.assertEqual(inv.problems, [])

    def test_lists_in_the_sandbox_root_read_only_as_the_default_principal(self):
        # One find for the root and every home's entries, not one per home.
        fake = FakeSandbox(self.tree)
        self.run_inventory(fake)
        listed = [argv[1] for argv, _ in fake.calls]
        rp = self.remote / "profiles"
        self.assertEqual(listed, [str(rp)])
        self.assertEqual(fake.calls[0][0][2:6], ["-mindepth", "1", "-maxdepth", str(gc.HOME_ENTRIES_DEPTH)])
        for argv, kwargs in fake.calls:
            self.assertEqual(argv[0], gc.REMOTE_FIND)
            self.assertNotIn("principal", kwargs)
            # subprocess refuses an argv with a NUL in it; find expands its
            # own escapes, so they travel as backslash text.
            self.assertFalse(any("\0" in a or "\t" in a for a in argv), argv)
            self.assertIn(r"\0", argv[-1])

    def test_entries_are_expected_per_kind_of_home_and_type(self):
        rp = self.remote / "profiles"
        self.tree[str(rp / "platform")] += [("USER.md", "1.0", "1", "f")]
        self.tree[str(rp / "cluster-a")] += [("kanban.db", "1.0", "0", "f"), ("skills", "1.0", "1", "d")]
        self.tree[str(rp / "platform")] = [
            (n, m, s, "f" if n == "state.db" else k) for n, m, s, k in self.tree[str(rp / "platform")]]
        inv = self.run_inventory(FakeSandbox(self.tree))
        got = {h.rsplit("/", 1)[1]: sorted(r[0] for r in rows) for h, rows in inv.unexpected.items()}
        self.assertEqual(got["platform"], ["USER.md", "dummy-git-repo", "dummy-gitops-state", "state.db"])
        self.assertEqual(got["cluster-a"], ["kanban.db", "skills"])
        self.assertEqual(gc.expected_entries("chat"), gc.SKELETON_ENTRIES)

    def test_a_non_utf8_name_is_reported_and_the_rest_survives(self):
        # The listing decodes with surrogateescape, so one bad byte costs one
        # name, not the home's whole inventory.
        fake = FakeSandbox(self.tree)
        self.run_inventory(fake)
        for _, kwargs in fake.calls:
            self.assertEqual(kwargs.get("errors"), "surrogateescape")
        raw = b"x\xff\t1.0\t1\tf\0dummy-gitops-state\t1.0\t88\tf\0".decode("utf-8", "surrogateescape")
        names = [r[0] for r in gc._parse_tree_listing(raw)]
        self.assertEqual(names, ["dummy-gitops-state", "x\udcff"])
        inv = gc.Inventory()
        inv.unexpected["/h"] = [(names[1], 1.0, 1, "f")]
        gc.append_log(gc._format_inventory(inv), self.home)
        self.assertIn("x\\udcff", (self.home / gc.LOGS_DIR / gc.LOG_FILE_NAME).read_text(encoding="utf-8"))

    def test_every_log_entry_is_one_line(self):
        gc.append_log(["kanban_workspace_gc: inventory skipped: Warning: added host\nclient_loop: send disconnect"], self.home)
        text = (self.home / gc.LOGS_DIR / gc.LOG_FILE_NAME).read_text(encoding="utf-8")
        self.assertEqual(len(text.splitlines()), 1)
        self.assertIn("added host client_loop", text)

    def test_a_name_cannot_forge_a_row(self):
        # A newline or a tab inside a name stays inside its NUL-terminated
        # record and is reported whole; neither becomes an expected entry.
        out = _find_output(("evil\nskills", "1.0", "1", "f"), ("evil\tskills", "1.0", "1", "f"))
        self.assertEqual([r[0] for r in gc._parse_tree_listing(out)], ["evil\tskills", "evil\nskills"])

    def test_malformed_records_are_skipped(self):
        out = "garbage\0" + _find_output(("x", "notatime", "1", "f"), ("", "1.0", "1", "f"), ("kept", "1.0", "1", "f"))
        self.assertEqual([r[0] for r in gc._parse_tree_listing(out)], ["kept"])

    def test_only_the_mirrors_displaced_names_are_expected(self):
        def expected(name):
            return gc._is_expected((name, 1.0, 1, "f"), gc.PLATFORM_HOME_ENTRIES)
        self.assertTrue(expected("scratch.displaced-20261010T000000"))
        self.assertFalse(expected("notes.displaced-20261010T000000"))
        self.assertFalse(expected(".displaced"))
        self.assertFalse(expected("scratch.displaced-notes.sh"))
        self.assertFalse(expected("scratch.displaced-20261010T000000\n"))
        # Only the skeleton is ever displaced inside a home.
        self.assertFalse(expected("skills.displaced-20261010T000000"))
        self.assertFalse(gc._is_expected(("kubeconfig.yaml.displaced-20261010T000000", 1.0, 1, "f"),
                                         gc.CLUSTER_HOME_ENTRIES))

    def test_skeleton_matches_the_mirror(self):
        # The mirror creates these in every home; if it grows one, the
        # inventory must not start reporting it as residue.
        shared = Path(__file__).resolve().parents[3] / "deploy" / "shared"
        sys.path.insert(0, str(shared))
        try:
            import sandbox_mirror
        finally:
            sys.path.remove(str(shared))
        self.assertEqual(set(sandbox_mirror.SKELETON_DIRS), set(gc.SKELETON_ENTRIES))
        self.assertLessEqual(sandbox_mirror.IMAGE_OWNED, set(gc.PLATFORM_HOME_ENTRIES))
        self.assertIn(sandbox_mirror.CLUSTER_IDENTITY_FILE, gc.CLUSTER_HOME_ENTRIES)
        self.assertTrue(sandbox_mirror.CLUSTER_PROFILE_PREFIX.endswith(gc.CLUSTER_PROFILE_PREFIX))
        self.assertEqual(sandbox_mirror.DISPLACED_SUFFIX + "-", gc.DISPLACED_MARK)

    def test_databases_match_the_entrypoint(self):
        import re
        entrypoint = (Path(__file__).resolve().parents[3] / "deploy" / "sandbox" / "entrypoint.sh").read_text()
        default = re.search(r'AGENT_POD_DATABASES="\$\{AGENT_POD_DATABASES:-([^}]*)\}"', entrypoint)
        self.assertIsNotNone(default)
        self.assertEqual({n for n in default.group(1).split()},
                         {n for n, k in gc.PLATFORM_HOME_ENTRIES.items() if n.endswith(".db")})
        roots = re.search(r'SANDBOX_HOME_ROOTS="\$\{SANDBOX_HOME_ROOTS:-([^}]*)\}"', entrypoint)
        self.assertIn(f"profiles/{gc.PLATFORM_PROFILE}", roots.group(1).split())

    def test_a_home_missing_in_the_sandbox_is_logged(self):
        # A profile on the agent pod whose sandbox home is missing: the one listing
        # has no row for it, and that is a logged problem, not a clean home.
        (self.profiles / "cluster-b").mkdir()
        inv = self.run_inventory(FakeSandbox(self.tree))
        self.assertEqual(len(inv.problems), 1)
        self.assertIn("cluster-b is missing in the sandbox", inv.problems[0])
        self.assertIn(str(self.remote / "profiles" / "platform"), inv.unexpected)

    def test_fifty_homes_cost_one_find(self):
        # The issue's acceptance: the inventory's sandbox cost does not grow with the fleet.
        rp = self.remote / "profiles"
        for i in range(50):
            name = f"cluster-{i:03d}"
            (self.profiles / name).mkdir()
            self.tree[str(rp)].append((name, "1.0", "1", "d"))
            self.tree[str(rp / name)] = [(n, "1.0", "4096", k) for n, k in gc.CLUSTER_HOME_ENTRIES.items()] + [
                ("probe.py", "1.0", "10", "f")]
        fake = FakeSandbox(self.tree)
        inv = self.run_inventory(fake)
        self.assertEqual(len([argv for argv, _ in fake.calls if argv[0] == gc.REMOTE_FIND]), 1)
        self.assertEqual(len(inv.unexpected), 51)
        self.assertEqual(inv.problems, [])

    def test_a_live_home_that_is_not_a_directory_is_flagged(self):
        rp = str(self.remote / "profiles")
        self.tree[rp] = [r if r[0] != "cluster-a" else ("cluster-a", "1.0", "4", "l") for r in self.tree[rp]]
        inv = self.run_inventory(FakeSandbox(self.tree))
        self.assertEqual(len(inv.problems), 1)
        self.assertIn("cluster-a is type 'l'", inv.problems[0])

    def test_a_listing_that_exits_non_zero_is_used_and_reported(self):
        # find keeps going past a home it cannot read and exits non-zero at the end:
        # the rows it printed are still the inventory, and the exit is a problem.
        rp = self.remote / "profiles"
        inner = FakeSandbox(self.tree)

        def fake(argv, **kwargs):
            result = inner(argv, **kwargs)
            return subprocess.CompletedProcess(argv, 1, result.stdout, f"find: '{rp / 'cluster-a' / 'x'}': Permission denied")

        inv = self.run_inventory(fake)
        self.assertIn(str(rp / "platform"), inv.unexpected)
        self.assertEqual([r[0] for r in inv.stale_homes], ["cluster-gone"])
        self.assertEqual(len(inv.problems), 1)
        self.assertIn("exited 1", inv.problems[0])
        self.assertIn("Permission denied", inv.problems[0])

    def test_a_listing_that_raises_is_a_problem_not_a_stop(self):
        rp = self.remote / "profiles"
        fake = FakeSandbox(self.tree, fail={str(rp): UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")})
        inv = self.run_inventory(fake)
        self.assertEqual(inv.unexpected, {})
        self.assertEqual(inv.agent_profiles, ["cluster-a", "platform"])
        self.assertEqual(len(inv.problems), 1)

    def test_an_unreachable_or_hung_sandbox_stops_after_one_try(self):
        for exc in (sandbox_exec.SandboxUnavailable("down"), subprocess.TimeoutExpired("ssh", 60)):
            fake = FakeSandbox(self.tree, fail={str(self.remote / "profiles"): exc})
            inv = self.run_inventory(fake)
            self.assertEqual(len(fake.calls), 1)
            self.assertEqual(len(inv.problems), 1)
            self.assertEqual(inv.unexpected, {})

    def test_report_is_capped(self):
        inv = gc.Inventory()
        inv.unexpected["/h"] = [(f"probe_{i:03}.py", 1760088420.0, 10, "f") for i in range(gc.INVENTORY_LIMIT + 5)]
        lines = gc._format_inventory(inv)
        self.assertIn("not moved", lines[0])
        self.assertEqual(len(lines), gc.INVENTORY_LIMIT + 2)
        self.assertIn("and 5 more", lines[-1])

    def run_main(self, fake, sweep=None):
        """`main()` end to end; returns (stdout, log file text) and clears the log."""
        import io
        hermes_cli = type(sys)("hermes_cli")
        hermes_cli.kanban_db = type("K", (), {"list_boards": staticmethod(lambda: [])})
        with patch.dict(sys.modules, {"hermes_cli": hermes_cli}), \
             patch.object(gc, "sweep_boards", return_value=sweep or gc.Sweep()), \
             patch.dict("os.environ", {"PLATFORM_AGENT_HOME": str(self.home)}), \
             patch.object(sandbox_exec, "sandbox_enabled", return_value=True), \
             patch.object(sandbox_exec, "_load_terminal_config", return_value={"workspace_root": str(self.remote)}), \
             patch.object(sandbox_exec, "run", side_effect=fake), \
             patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(gc.main(), 0)
        log = self.home / gc.LOGS_DIR / gc.LOG_FILE_NAME
        text = log.read_text(encoding="utf-8") if log.exists() else ""
        log.unlink(missing_ok=True)
        return out.getvalue(), text

    def test_main_logs_the_sweeps_removals(self):
        sweep = gc.Sweep()
        sweep.local_removed = ["t_1", "t_2"]
        sweep.remote_removed = ["t_1"]
        out, log = self.run_main(FakeSandbox(self.tree), sweep)
        self.assertEqual(out, "")
        self.assertIn("removed 2 on the agent pod, 1 in the sandbox", log)

    def test_a_broken_config_skips_the_inventory_not_the_job(self):
        import io
        hermes_cli = type(sys)("hermes_cli")
        hermes_cli.kanban_db = type("K", (), {"list_boards": staticmethod(lambda: [])})
        calls = iter([False, sandbox_exec.SandboxMisconfigured("gone")])

        def enabled():
            value = next(calls)
            if isinstance(value, Exception):
                raise value
            return value

        with patch.dict(sys.modules, {"hermes_cli": hermes_cli}), \
             patch.dict("os.environ", {"PLATFORM_AGENT_HOME": str(self.home)}), \
             patch.object(sandbox_exec, "sandbox_enabled", side_effect=enabled), \
             patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(gc.main(), 0)
        self.assertEqual(out.getvalue(), "")
        log = (self.home / gc.LOGS_DIR / gc.LOG_FILE_NAME).read_text(encoding="utf-8")
        self.assertIn("inventory skipped: gone", log)

    def test_main_logs_to_the_file_and_never_to_chat(self):
        fake = FakeSandbox(self.tree)
        out, log = self.run_main(fake)
        self.assertEqual(out, "")
        self.assertIn("dummy-gitops-state", log)
        # The nightly job removes the stale cluster home it found, and says so.
        self.assertIn("'cluster-gone' has no profile on the agent pod (mtime=2025-10-09T08:53:20Z, removed)", log)
        rms = [argv for argv, _ in fake.calls if argv[0] == gc.REMOTE_RM]
        self.assertEqual(rms, [[gc.REMOTE_RM, "-rf", "--", str(self.remote / "profiles" / "cluster-gone")]])

    def test_main_failure_paths_stay_out_of_chat(self):
        # The inventory's own failures are logged, never delivered. Only its listing
        # fails here: the cron and override sweeps list the same root, and a sandbox
        # that is down for them is a warning for chat by design.
        inventory_depth = ["-mindepth", "1", "-maxdepth", str(gc.HOME_ENTRIES_DEPTH)]
        for exc in (sandbox_exec.SandboxUnavailable("down"), subprocess.TimeoutExpired("ssh", 60),
                    UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")):
            inner = FakeSandbox(self.tree)

            def fake(argv, **kwargs):
                if argv[0] == gc.REMOTE_FIND and argv[2:6] == inventory_depth:
                    raise exc
                return inner(argv, **kwargs)

            out, log = self.run_main(fake)
            self.assertEqual(out, "", exc)
            self.assertIn(gc.LOG_PREFIX, log)

    def test_the_agent_home_root_is_not_the_sandbox_root(self):
        # agentHome moves the agent pod's root only: listings must use the
        # sandbox's published workspace root.
        fake = FakeSandbox(self.tree)
        self.run_main(fake)
        paths = [a for argv, _ in fake.calls for a in argv[1:] if a.startswith("/")]
        self.assertTrue(paths)
        self.assertTrue(all(p.startswith(str(self.remote)) for p in paths), paths)


class StaleHomesTest(_HomeFixture):
    """#2989 (b): a sandbox cluster home with no profile on the agent pod is removed."""

    def sweep(self, fake, inv=None, lock_root=None):
        inv = inv or self.run_inventory(fake)
        sweep = gc.Sweep()
        # The agent pod's data root, where create_profile's locks live too.
        with patch.object(sandbox_exec, "run", side_effect=fake), \
             patch.object(gc, "stale_home_lock_root", return_value=lock_root or self.home):
            gc.sweep_stale_homes(inv, self.remote, sweep)
        return inv, sweep

    def test_a_home_whose_profile_lock_is_held_is_left_for_the_next_run(self):
        # The lock create_profile and delete_profile hold (#4389): a scaffold of
        # this name is running now, and its sandbox home must not go under it.
        fake = FakeSandbox(self.tree)
        with profile_scaffold.profile_lock(self.home, "cluster-gone") as held:
            self.assertTrue(held)
            _, sweep = self.sweep(fake)
        self.assertEqual(self.rms(fake), [])
        self.assertEqual(sweep.stale_homes_removed, [])
        self.assertEqual(sweep.stale_homes_failed, [])
        self.assertEqual(sweep.warnings, [])
        # Released, the next run removes it.
        fake = FakeSandbox(self.tree)
        _, sweep = self.sweep(fake)
        self.assertEqual(sweep.stale_homes_removed, ["cluster-gone"])

    def test_the_lock_is_create_profiles_own(self):
        # Not a lookalike: the lock cluster_agent_profile takes for a create holds the sweep off.
        import cluster_agent_profile as cap
        fake = FakeSandbox(self.tree)
        with patch.object(cap, "HERMES_HOME", self.home), cap._profile_lock("cluster-gone") as held:
            self.assertTrue(held)
            _, sweep = self.sweep(fake)
        self.assertEqual(self.rms(fake), [])

    def test_the_lock_is_held_through_the_rm(self):
        # From the recheck to the rm: a scaffold cannot take the name in between.
        rp = self.remote / "profiles"
        home = self.home
        seen = []

        class Checking(FakeSandbox):
            def __call__(inner, argv, **kwargs):
                if argv[0] == gc.REMOTE_RM:
                    with profile_scaffold.profile_lock(home, "cluster-gone", blocking=False) as free:
                        seen.append(free)
                return super().__call__(argv, **kwargs)

        fake = Checking(self.tree)
        _, sweep = self.sweep(fake)
        self.assertEqual(sweep.stale_homes_removed, ["cluster-gone"])
        self.assertEqual(seen, [False], "the profile lock was free while the rm ran")
        self.assertIn(([gc.REMOTE_RM, "-rf", "--", str(rp / "cluster-gone")], sandbox_exec.TERMINAL_PRINCIPAL),
                      self.rms(fake))

    def test_the_lock_is_taken_before_the_pod_is_rechecked(self):
        # Lock, then recheck, then rm. Rechecked first, a scaffold could take the
        # lock, make its home and let go between the recheck and the sweep's lock.
        home = self.home
        seen = []
        real = gc._pod_home_present

        def recheck(path):
            with profile_scaffold.profile_lock(home, path.name, blocking=False) as free:
                seen.append((path.name, free))
            return real(path)

        fake = FakeSandbox(self.tree)
        with patch.object(gc, "_pod_home_present", side_effect=recheck):
            _, sweep = self.sweep(fake)
        self.assertEqual(sweep.stale_homes_removed, ["cluster-gone"])
        self.assertEqual(seen, [("cluster-gone", False)], "the pod was rechecked before the lock was held")

    def test_the_batch_past_the_limit_is_locked_too(self):
        rp = self.remote / "profiles"
        many = [f"cluster-old-{i:02d}" for i in range(gc.INVENTORY_LIMIT + 5)]
        self.tree[str(rp)] = [("platform", "1.0", "1", "d"), ("cluster-a", "1.0", "1", "d")] + [
            (n, "1.0", "1", "d") for n in many]
        last = many[-1]  # past INVENTORY_LIMIT: removed in the one batched rm
        fake = FakeSandbox(self.tree)
        with profile_scaffold.profile_lock(self.home, last) as held:
            self.assertTrue(held)
            _, sweep = self.sweep(fake)
        self.assertNotIn(last, sweep.stale_homes_removed)
        self.assertEqual(len(sweep.stale_homes_removed), len(many) - 1)
        for argv, _ in self.rms(fake):
            self.assertNotIn(str(rp / last), argv)

    def test_a_name_too_long_for_a_plain_lock_file_is_still_locked_and_removed(self):
        rp = self.remote / "profiles"
        long_name = "cluster-" + "x" * 245  # 253 bytes: a directory can have it, NAME.lock cannot
        self.tree[str(rp)].append((long_name, "1.0", "1", "d"))
        fake = FakeSandbox(self.tree)
        _, sweep = self.sweep(fake)
        self.assertIn(long_name, sweep.stale_homes_removed)
        self.assertEqual(sweep.warnings, [])
        fake = FakeSandbox(self.tree)
        with profile_scaffold.profile_lock(self.home, long_name) as held:
            self.assertTrue(held)
            _, sweep = self.sweep(fake)
        self.assertNotIn(long_name, sweep.stale_homes_removed)

    def test_a_lock_failure_beside_an_rm_failure_keeps_its_own_warning(self):
        # The rm bullet folds every warning appended since the sweep began; the
        # lock warning must not be folded into it, or truncated off its end.
        rp = self.remote / "profiles"
        self.tree[str(rp)] += [("cluster-nolock", "1.0", "1", "d"), ("cluster-stuck", "1.0", "1", "d")]
        real_lock = profile_scaffold.profile_lock

        def lock(root, name, blocking=True, on_error=None):
            if name == "cluster-nolock":
                on_error(PermissionError(13, "Permission denied"))
                return contextlib.nullcontext(False)
            return real_lock(root, name, blocking=blocking, on_error=on_error)

        class StuckRm(FakeSandbox):
            def __call__(inner, argv, **kwargs):
                if argv[0] == gc.REMOTE_RM and str(rp / "cluster-stuck") in argv:
                    inner.calls.append((argv, kwargs))
                    return subprocess.CompletedProcess(argv, 1, "", "rm: cannot remove: Directory not empty " + "x" * 500)
                return super().__call__(argv, **kwargs)

        fake = StuckRm(self.tree)
        with patch.object(gc, "profile_lock", side_effect=lock):
            _, sweep = self.sweep(fake)
        self.assertIn("cluster-stuck", sweep.stale_homes_failed)
        lock_warnings = [w for w in sweep.warnings if w.startswith("could not open the profile lock")]
        self.assertEqual(len(lock_warnings), 1, sweep.warnings)
        self.assertIn("cluster-nolock", lock_warnings[0])
        rm_warnings = [w for w in sweep.warnings if w.startswith("stale sandbox cluster home(s) not removed")]
        self.assertEqual(len(rm_warnings), 1, sweep.warnings)
        self.assertNotIn("could not open the profile lock", rm_warnings[0])

    def test_the_held_tail_is_removed_in_bounded_chunks(self):
        # Each held name keeps a descriptor until its rm; a tail of thousands in one
        # batch could leave the rm's own subprocess none.
        rp = self.remote / "profiles"
        many = [f"cluster-old-{i:03d}" for i in range(gc.INVENTORY_LIMIT + 7)]
        self.tree[str(rp)] = [("platform", "1.0", "1", "d"), ("cluster-a", "1.0", "1", "d")] + [
            (n, "1.0", "1", "d") for n in many]
        home = self.home
        held_at_rm = []

        class Counting(FakeSandbox):
            def __call__(inner, argv, **kwargs):
                if argv[0] == gc.REMOTE_RM:
                    busy = 0
                    for n in many:
                        with profile_scaffold.profile_lock(home, n, blocking=False) as free:
                            busy += not free
                    held_at_rm.append(busy)
                return super().__call__(argv, **kwargs)

        fake = Counting(self.tree)
        with patch.object(gc, "HELD_BATCH_MAX", 3):
            _, sweep = self.sweep(fake)
        self.assertEqual(sorted(sweep.stale_homes_removed), sorted(many))
        tail = [len(argv) - 3 for argv, _ in self.rms(fake)][gc.INVENTORY_LIMIT:]
        self.assertEqual(tail, [3, 3, 1])
        self.assertLessEqual(max(held_at_rm), 3)

    def test_a_lock_that_cannot_be_opened_removes_nothing_and_says_so(self):
        blocked = Path(self.tmp.name) / "not-a-dir"
        blocked.write_text("x")
        fake = FakeSandbox(self.tree)
        _, sweep = self.sweep(fake, lock_root=blocked)
        self.assertEqual(self.rms(fake), [])
        self.assertEqual(sweep.stale_homes_removed, [])
        self.assertTrue(any("could not open the profile lock for 1 stale sandbox cluster home" in w
                            for w in sweep.warnings), sweep.warnings)

    def rms(self, fake):
        return [(argv, kwargs.get("principal")) for argv, kwargs in fake.calls if argv[0] == gc.REMOTE_RM]

    def test_removes_stale_cluster_homes_only_as_the_models_account(self):
        rp = self.remote / "profiles"
        self.tree[str(rp)] += [("scratch-x", "1.0", "1", "d"), ("cluster-y z", "1.0", "1", "d"),
                               ("cluster-link", "1.0", "1", "l"), ("default", "1.0", "1", "d"),
                               ("cluster-nl\n", "1.0", "1", "d")]
        fake = FakeSandbox(self.tree)
        inv, sweep = self.sweep(fake)
        # Inventory: every directory the pod lacks is stale; the sweep takes the cluster ones.
        # A name with a trailing newline is not a profile name (fullmatch, not match).
        self.assertEqual([r[0] for r in inv.stale_homes], ["cluster-gone", "cluster-nl\n", "cluster-y z", "default", "scratch-x"])
        self.assertEqual(self.rms(fake), [([gc.REMOTE_RM, "-rf", "--", str(rp / "cluster-gone")],
                                           sandbox_exec.TERMINAL_PRINCIPAL)])
        self.assertEqual(sweep.stale_homes_removed, ["cluster-gone"])
        self.assertEqual(sweep.remote_removed, [])
        self.assertEqual(sweep.warnings, [])
        lines = gc._format_inventory(inv, sweep.stale_homes_removed, sweep.stale_homes_failed)
        self.assertIn("'cluster-gone' has no profile on the agent pod (mtime=2025-10-09T08:53:20Z, removed)", lines[0])
        # Two cluster names the sweep would not pass to rm, and two non-cluster homes.
        for line in lines[1:5]:
            self.assertIn("not eligible, not removed", line)

    def test_live_homes_are_never_removed(self):
        fake = FakeSandbox(self.tree)
        _, sweep = self.sweep(fake)
        for argv, _ in self.rms(fake):
            for live in ("platform", "cluster-a"):
                self.assertNotIn(str(self.remote / "profiles" / live), argv)
        self.assertEqual(sweep.stale_homes_removed, ["cluster-gone"])

    def test_the_sandbox_is_listed_before_the_pod_is_read(self):
        # A profile scaffolded between the two reads: its sandbox home appears
        # in the listing, and by the time the pod is read its pod home exists.
        rp = self.remote / "profiles"
        self.tree[str(rp)] += [("cluster-new", "1.0", "1", "d")]
        profiles = self.profiles

        class Racing(FakeSandbox):
            def __call__(inner, argv, **kwargs):
                if argv[0] == gc.REMOTE_FIND and argv[1] == str(rp):
                    (profiles / "cluster-new").mkdir(exist_ok=True)
                return super().__call__(argv, **kwargs)

        fake = Racing(self.tree)
        inv, sweep = self.sweep(fake)
        self.assertIn("cluster-new", inv.agent_profiles)
        self.assertEqual([r[0] for r in inv.stale_homes], ["cluster-gone"])
        self.assertEqual(sweep.stale_homes_removed, ["cluster-gone"])

    def test_a_home_the_pod_regained_before_the_rm_is_kept(self):
        # The inventory lists every live home between the pod read and the rm.
        # A cluster re-scaffolded in that window, under a name whose old sandbox
        # home is still stale, has a pod home again by the time the rm would
        # run: the pod is read once more and the name is dropped.
        profiles = self.profiles

        class Rescaffolding(FakeSandbox):
            def __call__(inner, argv, **kwargs):
                if argv[1] == "-P":  # the last sandbox call before the rm
                    (profiles / "cluster-gone").mkdir(exist_ok=True)
                return super().__call__(argv, **kwargs)

        fake = Rescaffolding(self.tree)
        inv, sweep = self.sweep(fake)
        self.assertEqual([r[0] for r in inv.stale_homes], ["cluster-gone"])
        self.assertEqual(self.rms(fake), [])
        self.assertEqual(sweep.stale_homes_removed, [])
        self.assertEqual(sweep.warnings, [])
        self.assertIn("(mtime=2025-10-09T08:53:20Z, not removed)",
                      gc._format_inventory(inv, sweep.stale_homes_removed, sweep.stale_homes_failed)[0])

    def test_the_pod_is_read_again_before_every_rm(self):
        # The check is per rm, not once for the run: a re-scaffold that lands
        # while an earlier home's rm is in flight still keeps the later home.
        rp = self.remote / "profiles"
        self.tree[str(rp)] += [("cluster-gone2", "1.0", "1", "d")]
        profiles = self.profiles

        class RescaffoldingDuringRm(FakeSandbox):
            def __call__(inner, argv, **kwargs):
                if argv[0] == gc.REMOTE_RM:
                    (profiles / "cluster-gone2").mkdir(exist_ok=True)
                return super().__call__(argv, **kwargs)

        fake = RescaffoldingDuringRm(self.tree)
        inv, sweep = self.sweep(fake)
        self.assertEqual([argv for argv, _ in self.rms(fake)], [[gc.REMOTE_RM, "-rf", "--", str(rp / "cluster-gone")]])
        self.assertEqual(sweep.stale_homes_removed, ["cluster-gone"])
        self.assertEqual(sweep.stale_homes_failed, [])
        self.assertEqual(sweep.warnings, [])

    def test_a_pod_that_lists_no_platform_profile_removes_nothing(self):
        shutil.rmtree(self.profiles / "platform")
        fake = FakeSandbox(self.tree)
        inv, sweep = self.sweep(fake)
        self.assertEqual([r[0] for r in inv.stale_homes], ["cluster-gone", "platform"])
        self.assertEqual(self.rms(fake), [])
        self.assertEqual(sweep.stale_homes_removed, [])
        self.assertEqual(len(sweep.warnings), 1, sweep.warnings)
        self.assertIn("lists no 'platform' profile", sweep.warnings[0])
        # Eligible but held back by the guard: plain "not removed", not "not eligible".
        self.assertIn("'cluster-gone' has no profile on the agent pod (mtime=2025-10-09T08:53:20Z, not removed)",
                      gc._format_inventory(inv, sweep.stale_homes_removed, sweep.stale_homes_failed)[0])

    def test_a_symlinked_profiles_root_removes_nothing(self):
        for linked in (str(self.remote), str(self.remote / "profiles")):
            fake = FakeSandbox(self.tree, linked=[linked])
            _, sweep = self.sweep(fake)
            self.assertEqual(self.rms(fake), [])
            self.assertEqual(sweep.stale_homes_removed, [])
            self.assertTrue(any("symlink" in w for w in sweep.warnings), sweep.warnings)

    def test_a_failed_rm_is_a_warning_for_that_home_only(self):
        # One rm per home: a home that cannot be removed is the only one logged
        # as not removed, and the others still go.
        rp = self.remote / "profiles"
        self.tree[str(rp)] += [("cluster-gone2", "1.0", "1", "d")]
        refused = str(rp / "cluster-gone")

        class Refusing(FakeSandbox):
            def __call__(inner, argv, **kwargs):
                if argv[0] == gc.REMOTE_RM and refused in argv:
                    inner.calls.append((argv, kwargs))
                    return subprocess.CompletedProcess(argv, 1, "", "rm: cannot remove: Permission denied")
                return super().__call__(argv, **kwargs)

        fake = Refusing(self.tree)
        inv, sweep = self.sweep(fake)
        self.assertEqual([argv for argv, _ in self.rms(fake)],
                         [[gc.REMOTE_RM, "-rf", "--", refused],
                          [gc.REMOTE_RM, "-rf", "--", str(rp / "cluster-gone2")]])
        self.assertEqual(sweep.stale_homes_removed, ["cluster-gone2"])
        self.assertEqual(sweep.stale_homes_failed, ["cluster-gone"])
        # One chat bullet for the run: it names the home and carries the rm's words.
        self.assertEqual(len(sweep.warnings), 1, sweep.warnings)
        self.assertIn("not removed: 'cluster-gone': ", sweep.warnings[0])
        self.assertIn("Permission denied", sweep.warnings[0])
        lines = gc._format_inventory(inv, sweep.stale_homes_removed, sweep.stale_homes_failed)
        self.assertIn("'cluster-gone' has no profile on the agent pod (mtime=2025-10-09T08:53:20Z, rm failed, not removed)", lines[0])
        self.assertIn("'cluster-gone2' has no profile on the agent pod (mtime=1970-01-01T00:00:01Z, removed)", lines[1])

    def test_a_flood_of_stale_homes_costs_one_more_rm_not_one_each(self):
        # Up to INVENTORY_LIMIT homes go one rm each (so one refusal names one
        # home); everything past that goes in a single rm, as the override
        # sweep does, so a worker that planted thousands cannot stretch the job.
        rp = self.remote / "profiles"
        flood = [f"cluster-junk-{i:04}" for i in range(gc.INVENTORY_LIMIT + 5)]
        self.tree[str(rp)] += [(n, "1.0", "1", "d") for n in flood]
        fake = FakeSandbox(self.tree)
        _, sweep = self.sweep(fake)
        rms = [argv for argv, _ in self.rms(fake)]
        self.assertEqual(len(rms), gc.INVENTORY_LIMIT + 1)
        self.assertTrue(all(len(a) == 4 for a in rms[:gc.INVENTORY_LIMIT]), rms[:2])
        self.assertEqual(len(rms[-1]) - 3, 1 + len(flood) - gc.INVENTORY_LIMIT)
        self.assertEqual(len(sweep.stale_homes_removed), 1 + len(flood))
        self.assertEqual(sweep.warnings, [])

    def test_a_flood_of_refusals_is_one_bullet_with_a_count(self):
        rp = self.remote / "profiles"
        flood = [f"cluster-junk-{i:04}" for i in range(2 * gc.INVENTORY_LIMIT + 9)]
        self.tree[str(rp)] += [(n, "1.0", "1", "d") for n in flood]

        class Refusing(FakeSandbox):
            def __call__(inner, argv, **kwargs):
                if argv[0] == gc.REMOTE_RM:
                    inner.calls.append((argv, kwargs))
                    return subprocess.CompletedProcess(argv, 1, "", "rm: cannot remove: Permission denied")
                return super().__call__(argv, **kwargs)

        _, sweep = self.sweep(Refusing(self.tree))
        self.assertEqual(sweep.stale_homes_removed, [])
        self.assertEqual(len(sweep.stale_homes_failed), 1 + len(flood))
        self.assertEqual(len(sweep.warnings), 1, len(sweep.warnings))
        self.assertIn(f" and {1 + len(flood) - gc.INVENTORY_LIMIT} more: ", sweep.warnings[0])
        self.assertLessEqual(len(sweep.warnings[0].split(": ", 1)[1]), 60 * gc.INVENTORY_LIMIT + gc.STDERR_EXCERPT_CHARS + 40)

    def test_an_unanswered_sandbox_leaves_no_stale_homes_to_sweep(self):
        fake = FakeSandbox(self.tree, fail={str(self.remote / "profiles"): sandbox_exec.SandboxUnavailable("down")})
        inv, sweep = self.sweep(fake)
        self.assertEqual(inv.stale_homes, [])
        self.assertEqual(inv.agent_profiles, [])
        self.assertEqual(self.rms(fake), [])
        self.assertEqual(sweep.warnings, [])



class CronRunsTest(unittest.TestCase):
    """#2989 (a): each cron agent run's directory is pruned after CRON_RUNS_MAX_AGE_DAYS."""

    NOW = 1_800_000_000.0
    OLD = NOW - (gc.CRON_RUNS_MAX_AGE_DAYS + 1) * 86400
    NEW = NOW - 3600

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.profiles = Path(self.tmp.name) / "profiles"
        self.runs = self.profiles.joinpath("platform", *gc.CRON_RUNS_PARTS)
        self.runs.mkdir(parents=True)

    def make_run(self, name, mtime):
        path = self.runs / name
        path.mkdir()
        (path / "probe.py").write_text("print(1)\n")
        os.utime(path, (mtime, mtime))
        return path

    def sweep(self, remote=None, fake=None):
        sweep = gc.Sweep()
        with patch.object(sandbox_exec, "run", side_effect=fake or (lambda *a, **k: None)):
            gc.sweep_cron_runs(self.profiles, remote, sweep, now=self.NOW)
        return sweep

    def test_old_runs_go_and_recent_ones_stay(self):
        old = self.make_run("compliance-audit_ex1", self.OLD)
        new = self.make_run("compliance-audit_ex2", self.NEW)
        sweep = self.sweep()
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())
        self.assertEqual(sweep.cron_runs_removed, ["platform/compliance-audit_ex1"])
        self.assertEqual(sweep.local_removed, [], "cron runs are not reported as kanban workspaces")

    def test_a_symlinked_runs_root_is_not_followed(self):
        # The model owns the volume: a runs root swapped for a link to somewhere
        # it wants emptied must not be pruned through.
        target = Path(self.tmp.name) / "precious"
        target.mkdir()
        keep = target / "old-but-not-ours"
        keep.mkdir()
        os.utime(keep, (self.OLD, self.OLD))
        shutil.rmtree(self.runs)
        self.runs.symlink_to(target)
        sweep = self.sweep()
        self.assertTrue(keep.exists())
        self.assertTrue(any("symlink" in w for w in sweep.warnings), sweep.warnings)

    def test_a_symlinked_cron_dir_is_not_followed(self):
        target = Path(self.tmp.name) / "elsewhere"
        (target / "runs" / "x").mkdir(parents=True)
        os.utime(target / "runs" / "x", (self.OLD, self.OLD))
        shutil.rmtree(self.runs.parent)
        self.runs.parent.symlink_to(target)
        self.sweep()
        self.assertTrue((target / "runs" / "x").exists())

    def test_a_stray_file_in_the_runs_root_goes_too(self):
        stray = self.runs / "note.txt"
        stray.write_text("x")
        os.utime(stray, (self.OLD, self.OLD))
        self.sweep()
        self.assertFalse(stray.exists())

    def test_an_unreachable_sandbox_is_tried_once_and_reported_once(self):
        (self.profiles / "cluster-a").mkdir()
        (self.profiles / "cluster-b").mkdir()
        calls = []

        def fake(argv, **kwargs):
            calls.append(argv)
            raise sandbox_exec.SandboxUnavailable("no route to host")

        sweep = self.sweep(Path("/sandbox-root"), fake)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len([w for w in sweep.warnings if "sandbox" in w]), 1, sweep.warnings)

    def test_the_nightly_job_prunes_and_logs_it(self):
        old = self.make_run("compliance-audit_ex1", self.OLD)
        import io
        home = self.profiles.parent
        hermes_cli = type(sys)("hermes_cli")
        hermes_cli.kanban_db = type("K", (), {"list_boards": staticmethod(lambda: [])})
        with patch.dict(sys.modules, {"hermes_cli": hermes_cli}), \
             patch.dict("os.environ", {"PLATFORM_AGENT_HOME": str(home)}), \
             patch.object(sandbox_exec, "sandbox_enabled", return_value=False), \
             patch.object(gc.time, "time", return_value=self.NOW), \
             patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(gc.main(), 0)
        self.assertFalse(old.exists())
        log = (home / gc.LOGS_DIR / gc.LOG_FILE_NAME).read_text(encoding="utf-8")
        self.assertIn("removed 1 cron run directories", log)

    def test_a_homes_cron_dir_is_expected_by_the_inventory(self):
        # session-command.sh creates <home>/cron/runs in the sandbox; the nightly
        # inventory must not report it as residue every night.
        self.assertEqual(gc.expected_entries("platform").get("cron"), "d")
        self.assertEqual(gc.expected_entries("cluster-a").get("cron"), "d")

    def test_the_sandbox_half_removes_the_old_runs_the_one_listing_names(self):
        # One find over the profiles root; only rows shaped <home>/cron/runs/<run>
        # for a home the pod has count, and only the old ones go.
        remote = Path("/sandbox-root")
        rruns = remote.joinpath("profiles", "platform", *gc.CRON_RUNS_PARTS)
        calls = []

        def fake(argv, **kwargs):
            calls.append(argv)
            if argv[0] == gc.REMOTE_FIND:
                return subprocess.CompletedProcess(argv, 0, _find_output(
                    ("platform/cron/runs/cron-a_ex1", str(self.OLD), "4096", "d"),
                    ("platform/cron/runs/cron-a_ex2", str(self.NEW), "4096", "d"),
                    ("platform/cron/runs/..", str(self.OLD), "4096", "d"),
                    ("platform/cron/cron-a_ex3", str(self.OLD), "4096", "d"),
                    ("platform/scratch/runs/cron-a_ex4", str(self.OLD), "4096", "d"),
                    ("ghost/cron/runs/cron-a_ex5", str(self.OLD), "4096", "d")), "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        sweep = self.sweep(remote, fake)
        finds = [a for a in calls if a[0] == gc.REMOTE_FIND]
        self.assertEqual(len(finds), 1)
        self.assertEqual(finds[0][1], str(remote / "profiles"))
        self.assertEqual(finds[0][-1], gc.TREE_FIND_FORMAT)
        rms = [a for a in calls if a[0] == gc.REMOTE_RM]
        self.assertEqual(rms, [[gc.REMOTE_RM, "-rf", "--", str(rruns / "cron-a_ex1")]])
        self.assertEqual(sweep.cron_runs_removed, ["sandbox platform/cron-a_ex1"])
        self.assertEqual(sweep.warnings, [])

    def test_fifty_homes_with_expired_runs_cost_one_find(self):
        # The issue's acceptance: the listing is O(1) in the fleet; the rm stays per home.
        names = [f"cluster-{i:03d}" for i in range(50)]
        for name in names:
            (self.profiles / name).mkdir()
        calls = []

        def fake(argv, **kwargs):
            calls.append(argv)
            if argv[0] == gc.REMOTE_FIND:
                return subprocess.CompletedProcess(argv, 0, _find_output(
                    *[(f"{n}/cron/runs/audit_ex1", str(self.OLD), "4096", "d") for n in names]), "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        sweep = self.sweep(Path("/sandbox-root"), fake)
        self.assertEqual(len([a for a in calls if a[0] == gc.REMOTE_FIND]), 1)
        self.assertEqual(len([a for a in calls if a[0] == gc.REMOTE_RM]), 50)
        self.assertEqual(len(sweep.cron_runs_removed), 50)

    @unittest.skipUnless(_find_supports_printf(), "needs a find with -printf")
    def test_the_shipped_find_lists_runs_through_real_directories_only(self):
        """The argv the sandbox gets, run against a real tree.

        The symlink check for this sweep is find's own -P: a runs root, a cron
        directory or a home swapped for a link is not descended into, so the
        listing cannot name anything behind one, and the prune keeps the walk out
        of every other tree in a home.
        """
        remote = Path(self.tmp.name) / "sandbox"
        rp = remote / "profiles"
        old_run = rp.joinpath("platform", *gc.CRON_RUNS_PARTS, "audit_ex1")
        old_run.mkdir(parents=True)
        new_run = rp.joinpath("platform", *gc.CRON_RUNS_PARTS, "audit_ex2")
        new_run.mkdir()
        decoy = rp / "platform" / "skills" / "cron" / "runs" / "audit_ex3"
        decoy.mkdir(parents=True)
        precious = Path(self.tmp.name) / "precious"
        for sub in ("home/cron/runs/keep1", "cron/runs/keep2", "runs/keep3"):
            (precious / sub).mkdir(parents=True)
        (rp / "cluster-a").symlink_to(precious / "home")
        (rp / "cluster-b").mkdir()
        (rp / "cluster-b" / "cron").symlink_to(precious / "cron")
        (rp / "cluster-c" / "cron").mkdir(parents=True)
        (rp / "cluster-c" / "cron" / "runs").symlink_to(precious / "runs")
        for path in (old_run, new_run, decoy, *(precious.rglob("keep*"))):
            os.utime(path, (self.OLD if path.name != "audit_ex2" else self.NEW,) * 2)
        for name in ("cluster-a", "cluster-b", "cluster-c"):
            (self.profiles / name).mkdir()
        sweep = self.sweep(remote, _local_sandbox)
        self.assertEqual(sweep.cron_runs_removed, ["sandbox platform/audit_ex1"])
        self.assertFalse(old_run.exists())
        self.assertTrue(new_run.is_dir())
        self.assertTrue(decoy.is_dir(), "the walk went into a home's skills tree")
        self.assertEqual(sorted(p.name for p in precious.rglob("keep*")), ["keep1", "keep2", "keep3"])
        self.assertEqual(sweep.warnings, [])


class OverridesTest(unittest.TestCase):
    """#3551: a worker's *_override copies of shipped trees are removed from every profile home."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.profiles = Path(self.tmp.name) / "profiles"
        self.home = self.profiles / "platform"
        (self.home / "skills" / "fleet-audit").mkdir(parents=True)

    def make_override(self, name, home=None):
        path = (home or self.home) / name
        (path / "fleet-audit" / "scripts").mkdir(parents=True)
        (path / "fleet-audit" / "scripts" / "audit_report.py").write_text("print('patched')\n")
        return path

    def sweep(self, remote=None, fake=None):
        sweep = gc.Sweep()
        with patch.object(sandbox_exec, "run", side_effect=fake or (lambda *a, **k: None)):
            gc.sweep_overrides(self.profiles, remote, sweep)
        return sweep

    def test_override_trees_go_and_shipped_trees_stay(self):
        skills = self.make_override("skills_override")
        scripts = self.make_override("scripts_override")
        underscored = self.make_override("fleet_audit_override")
        cluster = self.make_override("skills_override", self.profiles / "cluster-a")
        sweep = self.sweep()
        self.assertFalse(skills.exists())
        self.assertFalse(scripts.exists())
        self.assertFalse(underscored.exists())
        self.assertFalse(cluster.exists())
        self.assertTrue((self.home / "skills" / "fleet-audit").is_dir())
        self.assertEqual(sweep.overrides_removed,
                         ["cluster-a/skills_override", "platform/fleet_audit_override",
                          "platform/scripts_override", "platform/skills_override"])
        self.assertEqual(sweep.local_removed, [], "override trees are not reported as kanban workspaces")

    def test_only_the_suffix_at_the_top_of_a_home_counts(self):
        keep = [self.home / "override", self.home / "skills_overrides", self.home / "_override",
                self.home / "scratch" / "skills_override"]
        for path in keep:
            path.mkdir(parents=True)
        note = self.home / "notes_override"
        note.write_text("a file, not a tree")
        self.sweep()
        for path in keep:
            self.assertTrue(path.exists(), path)
        self.assertTrue(note.exists(), "a plain file is left to the inventory")

    def test_a_symlinked_override_is_unlinked_not_followed(self):
        target = Path(self.tmp.name) / "precious"
        (target / "keep").mkdir(parents=True)
        (self.home / "scripts_override").symlink_to(target)
        sweep = self.sweep()
        self.assertFalse(os.path.lexists(self.home / "scripts_override"))
        self.assertTrue((target / "keep").is_dir())
        self.assertEqual(sweep.overrides_removed, ["platform/scripts_override"])

    def test_a_symlinked_home_is_not_swept(self):
        target = Path(self.tmp.name) / "elsewhere"
        self.make_override("skills_override", target)
        (self.profiles / "cluster-b").symlink_to(target)
        sweep = self.sweep()
        self.assertTrue((target / "skills_override").exists())
        self.assertTrue(any("symlink" in w for w in sweep.warnings), sweep.warnings)

    def test_an_empty_symlinked_home_says_nothing(self):
        # Nothing to remove behind the link, so nothing for chat either.
        target = Path(self.tmp.name) / "elsewhere"
        target.mkdir()
        (self.profiles / "cluster-b").symlink_to(target)
        sweep = self.sweep()
        self.assertEqual(sweep.warnings, [])

    def test_a_home_the_sandbox_cannot_list_is_reported(self):
        def fake(argv, **kwargs):
            if argv[0] == gc.REMOTE_FIND:
                return subprocess.CompletedProcess(argv, 1, "", "find: Permission denied")
            return subprocess.CompletedProcess(argv, 0, "", "")

        sweep = self.sweep(Path("/sandbox-root"), fake)
        self.assertTrue(any("exited 1" in w and "Permission denied" in w for w in sweep.warnings), sweep.warnings)

    def test_a_profiles_root_the_sandbox_has_not_received_says_nothing(self):
        def fake(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 1, "", "/usr/bin/find: '/sandbox-root/profiles': No such file or directory")

        sweep = self.sweep(Path("/sandbox-root"), fake)
        self.assertEqual(sweep.warnings, [])

    def test_a_vanished_entry_mid_listing_still_reports_and_sweeps(self):
        rhome = Path("/sandbox-root") / "profiles" / "platform"
        calls = []

        def fake(argv, **kwargs):
            calls.append(argv)
            if argv[0] == gc.REMOTE_FIND:
                return subprocess.CompletedProcess(argv, 1, _find_output(("platform/skills_override", "1", "4096", "d")),
                                                   f"find: '{rhome}/tmp': No such file or directory")
            return subprocess.CompletedProcess(argv, 0, "", "")

        sweep = self.sweep(Path("/sandbox-root"), fake)
        self.assertEqual(sweep.overrides_removed, ["sandbox platform/skills_override"])
        self.assertTrue(any("exited 1" in w for w in sweep.warnings), sweep.warnings)

    def test_thousands_of_planted_trees_cost_one_extra_rm(self):
        names = [f"x{i:05d}_override" for i in range(gc.INVENTORY_LIMIT + 500)]
        calls = []

        def fake(argv, **kwargs):
            calls.append(argv)
            if argv[0] == gc.REMOTE_FIND:
                return subprocess.CompletedProcess(argv, 0, _find_output(*[(f"platform/{n}", "1", "4096", "d") for n in names]), "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        sweep = self.sweep(Path("/sandbox-root"), fake)
        self.assertEqual(len([a for a in calls if a[0] == gc.REMOTE_RM]), gc.INVENTORY_LIMIT + 1)
        self.assertEqual(len(sweep.overrides_removed), len(names))

    def test_one_unremovable_tree_does_not_hide_the_others(self):
        rhome = Path("/sandbox-root") / "profiles" / "platform"

        def fake(argv, **kwargs):
            if argv[0] == gc.REMOTE_FIND:
                return subprocess.CompletedProcess(argv, 0, _find_output(
                    ("platform/scripts_override", "1", "4096", "d"), ("platform/skills_override", "1", "4096", "d")), "")
            if str(rhome / "skills_override") in argv:
                return subprocess.CompletedProcess(argv, 1, "", "rm: cannot remove: Permission denied")
            return subprocess.CompletedProcess(argv, 0, "", "")

        sweep = self.sweep(Path("/sandbox-root"), fake)
        self.assertEqual(sweep.overrides_removed, ["sandbox platform/scripts_override"])
        self.assertTrue(any("Permission denied" in w for w in sweep.warnings), sweep.warnings)

    def test_a_down_sandbox_is_tried_once_across_both_sweeps(self):
        runs = self.profiles.joinpath("platform", *gc.CRON_RUNS_PARTS)
        runs.mkdir(parents=True)
        calls = []

        def fake(argv, **kwargs):
            calls.append(argv)
            raise sandbox_exec.SandboxUnavailable("no route to host")

        sweep = gc.Sweep()
        with patch.object(sandbox_exec, "run", side_effect=fake):
            remote = gc.sweep_cron_runs(self.profiles, Path("/sandbox-root"), sweep)
            remote = gc.sweep_overrides(self.profiles, remote, sweep)
        self.assertIsNone(remote)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len([w for w in sweep.warnings if "did not answer" in w]), 1, sweep.warnings)

    def test_the_sandbox_half_removes_the_overrides_the_one_listing_names(self):
        # One find over the profiles root at depth two; a tree or link with the
        # suffix at the top of a home the pod has goes, nothing else does.
        remote = Path("/sandbox-root")
        rhome = remote / "profiles" / "platform"
        calls = []

        def fake(argv, **kwargs):
            calls.append(argv)
            if argv[0] == gc.REMOTE_FIND:
                return subprocess.CompletedProcess(argv, 0, _find_output(
                    ("platform/skills_override", "1", "4096", "d"),
                    ("platform/scripts_override", "1", "4096", "l"),
                    ("platform/notes_override", "1", "10", "f"),
                    ("platform/skills", "1", "4096", "d"),
                    ("platform/..", "1", "4096", "d"),
                    ("ghost/skills_override", "1", "4096", "d")), "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        sweep = self.sweep(remote, fake)
        finds = [a for a in calls if a[0] == gc.REMOTE_FIND]
        self.assertEqual(len(finds), 1)
        self.assertEqual(finds[0][1:6], [str(remote / "profiles"), "-mindepth", "2", "-maxdepth", "2"])
        rms = [a for a in calls if a[0] == gc.REMOTE_RM]
        self.assertEqual(rms, [[gc.REMOTE_RM, "-rf", "--", str(rhome / "scripts_override")],
                               [gc.REMOTE_RM, "-rf", "--", str(rhome / "skills_override")]])
        self.assertEqual(sweep.overrides_removed, ["sandbox platform/scripts_override", "sandbox platform/skills_override"])
        self.assertEqual(sweep.warnings, [])

    def test_fifty_homes_with_override_trees_cost_one_find(self):
        names = [f"cluster-{i:03d}" for i in range(50)]
        for name in names:
            (self.profiles / name).mkdir()
        calls = []

        def fake(argv, **kwargs):
            calls.append(argv)
            if argv[0] == gc.REMOTE_FIND:
                return subprocess.CompletedProcess(argv, 0, _find_output(
                    *[(f"{n}/skills_override", "1", "4096", "d") for n in names]), "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        sweep = self.sweep(Path("/sandbox-root"), fake)
        self.assertEqual(len([a for a in calls if a[0] == gc.REMOTE_FIND]), 1)
        self.assertEqual(len([a for a in calls if a[0] == gc.REMOTE_RM]), 50)
        self.assertEqual(len(sweep.overrides_removed), 50)

    @unittest.skipUnless(_find_supports_printf(), "needs a find with -printf")
    def test_the_shipped_find_lists_overrides_through_real_directories_only(self):
        # As for the cron runs: a symlinked home is not descended into, and a tree
        # with the suffix below the top of a home is not at depth two.
        remote = Path(self.tmp.name) / "sandbox"
        rp = remote / "profiles"
        top = rp / "platform" / "skills_override"
        (top / "fleet-audit").mkdir(parents=True)
        nested = rp / "platform" / "scratch" / "skills_override"
        nested.mkdir(parents=True)
        precious = Path(self.tmp.name) / "precious"
        (precious / "skills_override").mkdir(parents=True)
        (rp / "cluster-a").symlink_to(precious)
        (self.profiles / "cluster-a").mkdir()
        sweep = self.sweep(remote, _local_sandbox)
        self.assertEqual(sweep.overrides_removed, ["sandbox platform/skills_override"])
        self.assertFalse(top.exists())
        self.assertTrue(nested.is_dir())
        self.assertTrue((precious / "skills_override").is_dir(), "the walk followed a symlinked home")
        self.assertEqual(sweep.warnings, [])

    def test_an_unreachable_sandbox_is_tried_once(self):
        (self.profiles / "cluster-a").mkdir()
        calls = []

        def fake(argv, **kwargs):
            calls.append(argv)
            raise sandbox_exec.SandboxUnavailable("no route to host")

        sweep = self.sweep(Path("/sandbox-root"), fake)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len([w for w in sweep.warnings if "sandbox" in w]), 1, sweep.warnings)

    def test_the_nightly_job_removes_and_logs_them(self):
        override = self.make_override("skills_override")
        import io
        home = self.profiles.parent
        hermes_cli = type(sys)("hermes_cli")
        hermes_cli.kanban_db = type("K", (), {"list_boards": staticmethod(lambda: [])})
        with patch.dict(sys.modules, {"hermes_cli": hermes_cli}), \
             patch.dict("os.environ", {"PLATFORM_AGENT_HOME": str(home)}), \
             patch.object(sandbox_exec, "sandbox_enabled", return_value=False), \
             patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(gc.main(), 0)
        self.assertFalse(override.exists())
        log = (home / gc.LOGS_DIR / gc.LOG_FILE_NAME).read_text(encoding="utf-8")
        self.assertIn("removed 1 override trees: platform/skills_override", log)

    def test_a_flood_of_overrides_is_logged_by_count_past_the_limit(self):
        import io
        home = self.profiles.parent
        for i in range(gc.INVENTORY_LIMIT + 3):
            (self.home / f"a{i:03d}_override").mkdir()
        hermes_cli = type(sys)("hermes_cli")
        hermes_cli.kanban_db = type("K", (), {"list_boards": staticmethod(lambda: [])})
        with patch.dict(sys.modules, {"hermes_cli": hermes_cli}), \
             patch.dict("os.environ", {"PLATFORM_AGENT_HOME": str(home)}), \
             patch.object(sandbox_exec, "sandbox_enabled", return_value=False), \
             patch("sys.stdout", new_callable=io.StringIO):
            gc.main()
        log = (home / gc.LOGS_DIR / gc.LOG_FILE_NAME).read_text(encoding="utf-8")
        self.assertIn(" and 3 more", log)

    def test_no_expected_home_entry_carries_the_suffix(self):
        for profile in ("platform", "cluster-a", "other"):
            for name in gc.expected_entries(profile):
                self.assertIsNone(gc.OVERRIDE_NAME.fullmatch(name), (profile, name))

    def test_a_trailing_newline_does_not_match(self):
        self.assertIsNone(gc.OVERRIDE_NAME.fullmatch("skills_override\n"))



class LockRootTest(unittest.TestCase):
    """create_profile and the stale-home sweep lock the same file under each one's roster (#4389).

    The reconcile, which creates, runs on the chat roster, where HERMES_HOME is the
    data root. This sweep runs on the platform roster, where HERMES_HOME is
    profiles/platform and the data root is PLATFORM_AGENT_HOME. The lock is only a
    lock if both resolve the same root.
    """

    def test_both_call_sites_resolve_the_same_lock_file(self):
        import importlib

        import cluster_agent_profile as cap
        root = "/srv/agent-data"
        chat = {"HERMES_HOME": root, "PLATFORM_AGENT_HOME": root}
        platform = {"HERMES_HOME": f"{root}/profiles/platform", "PLATFORM_AGENT_HOME": root}
        try:
            with patch.dict("os.environ", chat):
                create_root = importlib.reload(cap).profile_lock_root()
        finally:
            importlib.reload(cap)
        with patch.dict("os.environ", platform):
            sweep_root = gc.stale_home_lock_root()
        self.assertEqual(create_root, Path(root))
        self.assertEqual(sweep_root, create_root)
        self.assertEqual(sweep_root / profile_scaffold.PROFILE_LOCKS_DIRNAME / "cluster-x.lock",
                         create_root / profile_scaffold.PROFILE_LOCKS_DIRNAME / "cluster-x.lock")

if __name__ == "__main__":
    unittest.main(verbosity=2)

