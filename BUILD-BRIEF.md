# BUILD BRIEF: blastradius (Day 1 of 2, starts when Claude Code limit resets 12:20 AM EST Nov 13, 2026)

Source: ~/workspace/research_notes/worthy-build-ideas-deep-research-20261113-0251/report.md, Finding 1.
Owner rules: one build per day, everything fully working, NO AI wrappers, no em dashes anywhere.

## What it is
A destructive-command simulator for agent shell calls. CLI + Claude Code PreToolUse hook.
Given a shell command, it EXPANDS and SIMULATES it against the real filesystem (read-only)
and reports the actual blast radius before anything runs: every path that would be
deleted or overwritten, file count, total bytes/GB, how many targets are git-tracked,
and a block verdict. It never pattern-matches the command string as its primary method;
existing guards (karanb192 hooks, Armadaworks, safe-rm) only grep strings. Simulation
plus census is the product.

## Evidence (for README)
Adversa AI counts 9 documented agent data-destruction incidents in 14 months, several
with permission systems ON (https://adversa.ai/blog/ai-coding-agent-incidents/):
- Claude Code issue #10077: `rm -rf tests/ patches/ plan/ ~/`, trailing ~/ wiped the home dir, permission system on.
- Replit/SaaStr Jul 2025: production DB deleted during a code freeze, 1,200+ exec records.
- PocketOS Apr 2026: prod DB and backups deleted in about 9 seconds via one API call.
- Google Antigravity Nov 2025: unquoted spaces truncated an rmdir path to D:\ and wiped a partition.
Do NOT use the 116 GB story in the README (single secondary source, unverified).

## Scope (2-day build; today is Day 1)
Day 1 (this run): POSIX shell tokenizer/parser for a defined subset (&&, ;, |, redirects,
subshells, quoting); expansion engine (env vars including the empty-var case, ~, globs,
symlink and .. resolution; $(...) and other unresolvable constructs labelled UNRESOLVABLE
and treated fail-closed); verb handlers for rm, mv (including overwrite chains), and
output redirects (> and >>); read-only census of resolved targets (count, bytes,
git-tracked via git ls-files); policy thresholds; CLI output plus --json; exit codes
(0 ok, 1 warn, 2 block).
Day 2 (next run): cp, find -delete/-exec, git clean, truncate, dd of=, shred; pattern-tier
flags (flagged, not simulated) for aws s3 rm --recursive, kubectl delete, terraform destroy,
psql DROP; Claude Code PreToolUse hook adapter (hook JSON on stdin, exit 2 blocks);
README in the viral format used for agent-secrets; publish rails per the daily-build GOAL.md.

## Hard requirements
- The simulator must NEVER modify the filesystem. Property test: hash a fixture tree
  before and after a batch of simulations, assert identical.
- Fixture corpus from the real incidents: the #10077 command shape (trailing ~/),
  empty-variable expansion (rm -rf $EMPTY/), unquoted-space truncation, mv overwrite
  chain, glob overreach. Each incident fixture must produce BLOCK.
- Fail closed: anything the parser cannot resolve is UNRESOLVABLE and, above threshold,
  blocks. Never guess silently.
- Tests: stdlib unittest, golden files for expansion edge cases, all green before commit.
- Single file blastradius.py if feasible, stdlib only, Python 3.10+, no network, no LLM.
- Windows path simulation is OUT of scope; Windows short-name (8.3) forms are
  pattern-flagged as unresolvable-dangerous.

## Process
Build with Claude Code (~/.local/bin/claude, verify it responds first,
--permission-mode acceptEdits, never --dangerously-skip-permissions) in this directory.
Verify Day 1 scope independently (run the tests, run the incident fixtures, show real
output). Local git commit when green. Do NOT publish to GitHub yet (repo creation is
blocked pending the owner's PAT decision; backend only, never a browser). Save exact
state in the goal GOAL.md and report in the chat: what works, test counts, real demo
output for the #10077 fixture.
