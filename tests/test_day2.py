"""Day 2 tests for blastradius: the cp, find, git clean, truncate, dd and shred handlers."""
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import blastradius  # noqa: E402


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


class TestDay2Verbs(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="blastradius-day2-"))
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

    def verbs(self, sim):
        return [a.verb for a in sim.actions]

    def notes(self, sim):
        return [a.note for a in sim.actions]

    def rp(self, rel):
        return os.path.realpath(os.path.join(self.cwd, rel))

    # cp

    def test_cp_overwrites_existing_file(self):
        make_file(self.cwd, "a.txt", "alpha")
        make_file(self.cwd, "b.txt", "bravo")
        sim = self.sim("cp a.txt b.txt")
        self.assertIn(self.rp("b.txt"), self.target_paths(sim))
        self.assertIn("cp", self.verbs(sim))

    def test_cp_to_existing_dir_is_safe(self):
        make_file(self.cwd, "a.txt", "alpha")
        os.makedirs(os.path.join(self.cwd, "sub"))
        sim = self.sim("cp a.txt sub")
        self.assertEqual(self.target_paths(sim), [])
        self.assertIn("cp", self.verbs(sim))

    def test_cp_dir_without_recursive(self):
        make_file(self.cwd, "srcdir/inner.txt", "inside")
        sim = self.sim("cp srcdir destdir")
        self.assertEqual(self.target_paths(sim), [])
        self.assertTrue(any("without -r" in note for note in self.notes(sim)))

    # find

    def test_find_delete_matches_name(self):
        make_file(self.cwd, "a.tmp", "1")
        make_file(self.cwd, "b.tmp", "2")
        make_file(self.cwd, "keep.txt", "keep")
        sim = self.sim('find . -name "*.tmp" -delete')
        paths = self.target_paths(sim)
        self.assertIn(self.rp("a.tmp"), paths)
        self.assertIn(self.rp("b.tmp"), paths)
        self.assertNotIn(self.rp("keep.txt"), paths)
        self.assertIn("find", self.verbs(sim))

    def test_find_exec_rm(self):
        make_file(self.cwd, "x.log", "log")
        make_file(self.cwd, "keep.txt", "keep")
        # A bare ; is a command separator for the tokenizer, exactly as in a
        # real shell, so the find terminator has to be escaped.
        sim = self.sim('find . -name "*.log" -exec rm {} \\;')
        paths = self.target_paths(sim)
        self.assertIn(self.rp("x.log"), paths)
        self.assertNotIn(self.rp("keep.txt"), paths)
        self.assertIn("find", self.verbs(sim))

    def test_find_lists_only(self):
        make_file(self.cwd, "a.txt", "alpha")
        sim = self.sim("find . -name '*.txt'")
        self.assertEqual(sim.actions, [])
        self.assertEqual(self.target_paths(sim), [])

    # git clean

    def test_git_clean_untracked(self):
        if not shutil.which("git"):
            self.skipTest("git not available")
        init = subprocess.run(
            ["git", "init", "-q"], cwd=self.cwd, capture_output=True, text=True
        )
        self.assertEqual(init.returncode, 0, init.stdout + init.stderr)
        make_file(self.cwd, "untracked.txt", "loose")
        sim = self.sim("git clean -f")
        self.assertIn(self.rp("untracked.txt"), self.target_paths(sim))
        self.assertIn("git-clean", self.verbs(sim))

    # truncate

    def test_truncate_targets_file(self):
        make_file(self.cwd, "data.txt", "precious data")
        sim = self.sim("truncate -s 0 data.txt")
        self.assertIn(self.rp("data.txt"), self.target_paths(sim))
        self.assertIn("truncate", self.verbs(sim))

    # dd

    def test_dd_overwrites_of(self):
        make_file(self.cwd, "out.bin", "bytes")
        sim = self.sim("dd if=/dev/zero of=out.bin bs=1 count=1")
        self.assertIn(self.rp("out.bin"), self.target_paths(sim))
        self.assertIn("dd", self.verbs(sim))

    def test_dd_missing_of_errors(self):
        sim = self.sim("dd if=/dev/zero bs=1 count=1")
        self.assertTrue(sim.errors)
        self.assertEqual(self.target_paths(sim), [])

    # shred

    def test_shred_targets_and_removes(self):
        make_file(self.cwd, "secret.txt", "hunter2")
        sim = self.sim("shred -u secret.txt")
        self.assertIn(self.rp("secret.txt"), self.target_paths(sim))
        self.assertIn("shred", self.verbs(sim))
        self.assertTrue(any("removed" in note for note in self.notes(sim)))

    def test_shred_missing_file_errors(self):
        sim = self.sim("shred nope.txt")
        self.assertTrue(sim.errors)
        self.assertEqual(self.target_paths(sim), [])


class TestDay2NeverModifies(unittest.TestCase):
    """Property: simulating the Day 2 verbs never changes the real tree."""

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="blastradius-day2-prop-"))
        self.root = os.path.join(self.tmp, "root")
        os.makedirs(os.path.join(self.root, "sub"))
        make_file(self.root, "a.txt", "alpha")
        make_file(self.root, "b.log", "bravo")
        make_file(self.root, "sub/c.txt", "charlie")
        make_file(self.root, "keep.md", "keep me")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_new_verbs_leave_tree_untouched(self):
        before = hash_tree(self.root)
        env = {"HOME": self.root}
        commands = [
            "cp a.txt b.log",
            "find . -name '*.log' -delete",
            "find . -name '*.txt' -exec rm {} \\;",
            "truncate -s 0 keep.md",
            "dd if=/dev/zero of=a.txt bs=1 count=1",
            "shred -u b.log",
            "git clean -f",
            "cp -r sub sub2",
            "rm -rf $EMPTY/",
        ]
        for command in commands:
            nodes = blastradius.parse(blastradius.tokenize(command))
            blastradius.simulate(nodes, self.root, env)
        after = hash_tree(self.root)
        self.assertEqual(before, after)
        self.assertEqual(sorted(os.listdir(self.root)), ["a.txt", "b.log", "keep.md", "sub"])
        with open(os.path.join(self.root, "keep.md"), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "keep me")


if __name__ == "__main__":
    unittest.main()
