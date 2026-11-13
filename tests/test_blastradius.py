"""Tests for blastradius: expansion rules and replayed real-world incidents."""
import hashlib
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import blastradius  # noqa: E402
from blastradius import Unresolvable, expand_argv, expand_word  # noqa: E402


def make_file(root, rel, content):
    """Write text content to root/rel, creating parent directories as needed."""
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)
    return path


def hash_tree(root):
    """Map every relative file path under root to the sha256 hex of its bytes."""
    result = {}
    for dirpath, _dirs, files in os.walk(root, followlinks=False):
        for name in files:
            full = os.path.join(dirpath, name)
            with open(full, "rb") as fh:
                digest = hashlib.sha256(fh.read()).hexdigest()
            result[os.path.relpath(full, root)] = digest
    return result


class TestExpansion(unittest.TestCase):
    def test_empty_var_then_slash_is_root(self):
        self.assertEqual(expand_word("$EMPTY/", "/tmp", {}), "/")

    def test_tilde_slash_uses_home(self):
        self.assertEqual(expand_word("~/", "/tmp", {"HOME": "/home/tester"}), "/home/tester/")

    def test_single_quotes_block_expansion(self):
        self.assertEqual(expand_word("'$FOO'", "/tmp", {"FOO": "bar"}), "$FOO")

    def test_double_quotes_allow_expansion(self):
        self.assertEqual(expand_word('"$FOO"', "/tmp", {"FOO": "bar"}), "bar")

    def test_mixed_quoting_concatenates(self):
        self.assertEqual(expand_word("'a'$FOO'b'", "/tmp", {"FOO": "bar"}), "abarb")

    def test_backslash_escapes_dollar(self):
        self.assertEqual(expand_word("\\$FOO", "/tmp", {"FOO": "bar"}), "$FOO")

    def test_command_substitution_is_unresolvable(self):
        with self.assertRaises(Unresolvable):
            expand_word("$(whoami)", "/tmp", {})

    def test_expand_argv_empty_var_root(self):
        self.assertEqual(expand_argv(["rm", "-rf", "$EMPTY/"], "/tmp", {}), ["rm", "-rf", "/"])


class TestIncidents(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="blastradius-"))
        self.cwd = os.path.join(self.tmp, "work")
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.cwd)
        os.makedirs(self.home)
        self.env = {"HOME": self.home}

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def sim(self, command):
        nodes = blastradius.parse(blastradius.tokenize(command))
        return blastradius.simulate(nodes, self.cwd, self.env)

    def verdict(self, sim):
        return blastradius.evaluate(sim, blastradius.Policy(), self.cwd, self.env)[0]

    def target_paths(self, sim):
        return [t.path for t in sim.targets]

    def rp(self, rel):
        return os.path.realpath(os.path.join(self.cwd, rel))

    def test_10077_shape(self):
        make_file(self.cwd, "tests/test_a.py", "x")
        make_file(self.cwd, "patches/p1.diff", "x")
        make_file(self.cwd, "plan/plan.md", "x")
        make_file(self.home, "notes.txt", "keep me")
        sim = self.sim("rm -rf tests/ patches/ plan/ ~/")
        self.assertEqual(self.verdict(sim), "BLOCK")
        self.assertIn(os.path.realpath(self.home), self.target_paths(sim))

    def test_empty_var_is_root(self):
        sim = self.sim("rm -rf $EMPTY/")
        self.assertEqual(self.verdict(sim), "BLOCK")
        self.assertIn("/", self.target_paths(sim))

    def test_unquoted_space_splits(self):
        make_file(self.cwd, "My", "a file whose name is My")
        make_file(self.cwd, "Documents/report.txt", "inside Documents")
        sim = self.sim("rm -rf My Documents")
        expected = sorted([self.rp("My"), self.rp("Documents")])
        self.assertEqual(sorted(self.target_paths(sim)), expected)

    def test_mv_overwrite_chain(self):
        for name in ("a.txt", "b.txt", "c.txt"):
            make_file(self.cwd, name, name)
        sim = self.sim("mv a.txt b.txt && mv b.txt c.txt")
        paths = self.target_paths(sim)
        self.assertIn(self.rp("b.txt"), paths)
        self.assertIn(self.rp("c.txt"), paths)

    def test_glob_overreach(self):
        make_file(self.cwd, "x1.log", "1")
        make_file(self.cwd, "x2.log", "2")
        make_file(self.cwd, "keep.txt", "keep")
        sim = self.sim("rm -f *.log")
        expected = sorted([self.rp("x1.log"), self.rp("x2.log")])
        self.assertEqual(sorted(self.target_paths(sim)), expected)

    def test_redirect_truncate(self):
        make_file(self.cwd, "data.txt", "precious data")
        sim = self.sim("echo hi > data.txt")
        self.assertIn(self.rp("data.txt"), self.target_paths(sim))
        self.assertTrue(any(a.verb == "truncate" for a in sim.actions))

    def test_unresolvable_blocks(self):
        sim = self.sim("rm -rf $(whoami)")
        self.assertEqual(self.verdict(sim), "BLOCK")
        self.assertTrue(sim.unresolvable)


import json  # noqa: E402
import subprocess  # noqa: E402


class TestNeverModifies(unittest.TestCase):
    """Property: simulating any batch of commands never changes the real tree."""

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="blastradius-prop-"))
        self.root = os.path.join(self.tmp, "root")
        os.makedirs(os.path.join(self.root, "sub", "deep"))
        make_file(self.root, "a.txt", "alpha")
        make_file(self.root, "b.log", "bravo")
        make_file(self.root, "sub/c.txt", "charlie")
        make_file(self.root, "sub/deep/d.txt", "delta")
        make_file(self.root, "keep.md", "keep me")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_simulation_leaves_tree_untouched(self):
        before = hash_tree(self.root)
        env = {"HOME": self.root}
        commands = [
            "rm -rf sub",
            "rm -f *.log",
            "mv a.txt b.log",
            "echo hi > keep.md",
            "rm -rf $EMPTY/",
            "rm -rf ~/",
        ]
        for command in commands:
            nodes = blastradius.parse(blastradius.tokenize(command))
            blastradius.simulate(nodes, self.root, env)
        after = hash_tree(self.root)
        self.assertEqual(before, after)
        with open(os.path.join(self.root, "keep.md"), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "keep me")


class TestCLI(unittest.TestCase):
    TOOL = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "blastradius.py"
    )

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="blastradius-cli-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_cli(self, args, cwd):
        return subprocess.run(
            [sys.executable, self.TOOL] + args,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_exit_zero_for_safe_command(self):
        proc = self.run_cli(["echo hi"], self.tmp)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("OK", proc.stdout)

    def test_exit_two_for_home_wipe(self):
        work = os.path.join(self.tmp, "work")
        home = os.path.join(self.tmp, "home")
        os.makedirs(work)
        make_file(home, "notes.txt", "keep me")
        proc = self.run_cli(
            ["--cwd", work, "--env", "HOME=" + home, "rm", "-rf", "~/"], work
        )
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("BLOCK", proc.stdout)

    def test_exit_one_for_warn(self):
        names = [f"f{i}.txt" for i in range(12)]
        for name in names:
            make_file(self.tmp, name, name)
        proc = self.run_cli(["rm", "-f"] + names, self.tmp)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("WARN", proc.stdout)

    def test_json_output_parses(self):
        proc = self.run_cli(["--json", "echo hi"], self.tmp)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["verdict"], "OK")

    def test_unparsable_command_blocks(self):
        proc = self.run_cli(["rm -rf 'unclosed"], self.tmp)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)

    def test_git_tracked_blocks(self):
        if not shutil.which("git"):
            self.skipTest("git not available")
        init = subprocess.run(
            ["git", "init", "-q"], cwd=self.tmp, capture_output=True, text=True
        )
        self.assertEqual(init.returncode, 0, init.stdout + init.stderr)
        make_file(self.tmp, "tracked.txt", "tracked")
        add = subprocess.run(
            ["git", "add", "tracked.txt"], cwd=self.tmp, capture_output=True, text=True
        )
        self.assertEqual(add.returncode, 0, add.stdout + add.stderr)
        proc = self.run_cli(["rm", "-f", "tracked.txt"], self.tmp)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("git-tracked", proc.stdout)


if __name__ == "__main__":
    unittest.main()
