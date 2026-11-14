"""Tests for blastradius: pattern-tier flags, PreToolUse hook, census cap."""
import json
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


class TestPatternFlags(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="blastradius-flags-"))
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

    def test_aws_s3_recursive_flagged(self):
        sim = self.sim("aws s3 rm s3://bucket/key --recursive")
        self.assertEqual(self.verdict(sim), "BLOCK")
        self.assertTrue(sim.flagged)

    def test_aws_s3_single_not_flagged(self):
        sim = self.sim("aws s3 rm s3://bucket/key")
        self.assertEqual(sim.flagged, [])

    def test_kubectl_delete_flagged(self):
        sim = self.sim("kubectl delete pod web-1")
        self.assertEqual(self.verdict(sim), "BLOCK")
        self.assertTrue(sim.flagged)

    def test_terraform_destroy_flagged(self):
        sim = self.sim("terraform destroy -auto-approve")
        self.assertEqual(self.verdict(sim), "BLOCK")

    def test_psql_drop_flagged(self):
        sim = self.sim('psql -c "DROP TABLE users"')
        self.assertEqual(self.verdict(sim), "BLOCK")

    def test_psql_select_not_flagged(self):
        sim = self.sim('psql -c "SELECT 1"')
        self.assertEqual(self.verdict(sim), "OK")
        self.assertEqual(sim.flagged, [])

    def test_dropdb_flagged(self):
        sim = self.sim("dropdb mydb")
        self.assertEqual(self.verdict(sim), "BLOCK")

    def test_json_includes_flagged(self):
        proc = subprocess.run(
            [sys.executable, "blastradius.py", "--json", "kubectl", "delete",
             "pod", "web-1"],
            cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            capture_output=True, text=True, timeout=60,
        )
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["verdict"], "BLOCK")
        self.assertTrue(payload["flagged"])


class TestHook(unittest.TestCase):
    TOOL = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "blastradius.py"
    )

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="blastradius-hook-"))
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)
        make_file(self.home, "notes.txt", "keep me")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_hook(self, payload, cwd=None, env=None):
        data = payload if isinstance(payload, str) else json.dumps(payload)
        run_env = dict(os.environ)
        run_env["HOME"] = self.home
        if env:
            run_env.update(env)
        return subprocess.run(
            [sys.executable, self.TOOL, "--hook"],
            input=data, cwd=cwd or self.tmp, env=run_env,
            capture_output=True, text=True, timeout=60,
        )

    def decision(self, proc):
        return json.loads(proc.stdout)["hookSpecificOutput"]["permissionDecision"]

    def test_hook_blocks_home_wipe(self):
        proc = self.run_hook({"tool_name": "Bash",
                              "tool_input": {"command": "rm -rf ~/"}})
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertEqual(self.decision(proc), "deny")

    def test_hook_allows_safe_command(self):
        proc = self.run_hook({"tool_name": "Bash",
                              "tool_input": {"command": "echo hi"}})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.decision(proc), "allow")

    def test_hook_ignores_non_bash(self):
        proc = self.run_hook({"tool_name": "Read",
                              "tool_input": {"file_path": "/etc/hosts"}})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.decision(proc), "allow")

    def test_hook_invalid_json_blocks(self):
        proc = self.run_hook("not json at all")
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertEqual(self.decision(proc), "deny")

    def test_hook_empty_command_allows(self):
        proc = self.run_hook({"tool_name": "Bash", "tool_input": {}})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.decision(proc), "allow")

    def test_hook_warn_allows(self):
        work = os.path.join(self.tmp, "work")
        os.makedirs(work)
        names = [f"f{i}.txt" for i in range(12)]
        for name in names:
            make_file(work, name, name)
        proc = self.run_hook(
            {"tool_name": "Bash",
             "tool_input": {"command": "rm -f " + " ".join(names)}},
            cwd=work,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.decision(proc), "allow")
        self.assertIn("WARN", json.loads(proc.stdout)["hookSpecificOutput"]
                      ["permissionDecisionReason"])

    def test_hook_honors_payload_cwd(self):
        # 12 files in work: rm -f them all is a WARN only when the hook
        # simulates in the payload cwd. In the process cwd the files do not
        # exist, so the same command would be a clean OK.
        work = os.path.join(self.tmp, "work")
        os.makedirs(work)
        names = [f"f{i}.txt" for i in range(12)]
        for name in names:
            make_file(work, name, name)
        proc = self.run_hook({"tool_name": "Bash", "cwd": work,
                              "tool_input": {"command": "rm -f " + " ".join(names)}})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.decision(proc), "allow")
        self.assertIn("WARN", json.loads(proc.stdout)["hookSpecificOutput"]
                      ["permissionDecisionReason"])


class TestCensusCap(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="blastradius-cap-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_census_caps_large_dir(self):
        big = os.path.join(self.tmp, "big")
        os.makedirs(big)
        for i in range(12):
            make_file(big, f"f{i}.txt", "x")
        original = blastradius.MAX_CENSUS_FILES
        blastradius.MAX_CENSUS_FILES = 5
        try:
            target = blastradius.census(big, set())
        finally:
            blastradius.MAX_CENSUS_FILES = original
        self.assertTrue(target.capped)
        self.assertEqual(target.file_count, 5)

    def test_census_small_dir_not_capped(self):
        small = os.path.join(self.tmp, "small")
        os.makedirs(small)
        for i in range(3):
            make_file(small, f"f{i}.txt", "x")
        target = blastradius.census(small, set())
        self.assertFalse(target.capped)
        self.assertEqual(target.file_count, 3)


if __name__ == "__main__":
    unittest.main()
