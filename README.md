# blastradius

### Your AI agent typed `rm -rf tests/ patches/ plan/ ~/`. The permission system said yes. The home directory is gone.

`blastradius` simulates a shell command against the real filesystem, read-only, and reports exactly what it would destroy before anything runs: every path, file count, total bytes, which targets are git-tracked, and a block verdict.

One Python file. Standard library only. No install, no network, no AI, no account. It runs in about a second.

```sh
python3 blastradius.py rm -rf tests/ patches/ plan/ ~/
```

```
blastradius: BLOCK
  - target is the home directory /tmp/demo-home
targets: 4 files, 10 bytes
  dir /tmp/demo-project/tests (1 files, 1 bytes)
  dir /tmp/demo-project/patches (1 files, 1 bytes)
  dir /tmp/demo-project/plan (1 files, 1 bytes)
  dir /tmp/demo-home (1 files, 7 bytes)
```

That output is real, from the test fixtures in this repo. The four directories are still there. Nothing was deleted.

---

## How does a home directory get wiped by an agent that asked permission?

The command looks safe. `rm -rf` on three project folders, then `~/`. The trailing `~/` is the whole home directory, and the permission prompt showed the command, not the blast radius. A human reading `rm -rf tests/ patches/ plan/ ~/` has to notice that the last operand is home. An agent in the middle of a long task does not always notice.

It gets worse in the cases a string check cannot see at all:

- `rm -rf $EMPTY/` where `$EMPTY` is unset expands to `rm -rf /`. The command string contains no `/` on its own. The expansion is the danger.
- `rm -rf My Documents` is not one path with a space. It is two paths, `My` and `Documents`, and the second one is a whole folder.
- `rm -f *.log` deletes whatever the glob matches today, which is not what it matched yesterday.
- `mv a.txt b.txt && mv b.txt c.txt` silently overwrites `c.txt` in the second step.

Permission systems ask whether a command looks dangerous. This one measures what it would actually destroy.

## This is not hypothetical. It is measured.

Adversa AI counts 9 documented agent data-destruction incidents in 14 months, several with permission systems ON (https://adversa.ai/blog/ai-coding-agent-incidents/):

- **Claude Code issue #10077:** `rm -rf tests/ patches/ plan/ ~/`, trailing `~/` wiped the home dir, permission system on.
- **Replit / SaaStr, Jul 2025:** production DB deleted during a code freeze, 1,200+ exec records.
- **PocketOS, Apr 2026:** prod DB and backups deleted in about 9 seconds via one API call.
- **Google Antigravity, Nov 2025:** unquoted spaces truncated an rmdir path to `D:\` and wiped a partition.

Why do the existing guards miss these? Hooks like karanb192's, Armadaworks, and safe-rm grep the command string. A string check cannot see that `$EMPTY/` becomes `/`, or that `~/` is a home directory, or that `*.log` matches 400 files today. `blastradius` expands the command first (env vars including the empty-var case, `~`, globs, symlinks, `..` resolution) and then measures the real targets on disk. Anything it cannot resolve statically (`$(...)`, backticks, process substitution, special parameters) is UNRESOLVABLE and blocks fail-closed instead of being guessed at.

## Where and when to use it

| Moment | Run | Why |
|---|---|---|
| Before letting an agent run shell commands in a real repo | `blastradius.py --hook` as a PreToolUse hook | The dangerous call never reaches the shell. Exit 2 blocks it. |
| Before running a destructive command you pasted from somewhere | `blastradius.py <command>` | Takes a second. See the blast radius first. |
| In CI, on scripts that delete or move files | `blastradius.py --json <command>` | Machine-readable report, proper exit codes, nothing to install. |
| After an agent proposes a cleanup | `blastradius.py rm -rf ...` | The proposal gets measured, not eyeballed. |
| On a command with a glob, a variable, or a `~` in it | `blastradius.py <command>` | Exactly the cases where the string lies about the targets. |

**Who this is for:** anyone running Claude Code, Cursor, or another agent with shell access in a real repo. Solo devs, teams sharing agent configs, and anyone who has ever watched an agent type `rm -rf` and held their breath.

## The commands

| Command | What it does | Changes files? |
|---|---|---|
| `blastradius.py <command...>` | Simulates the command and prints the blast radius with a verdict | No, never |
| `blastradius.py --json <command...>` | Same simulation as a JSON report | No |
| `blastradius.py --hook` | Reads a Claude Code PreToolUse event from stdin, prints allow/deny JSON | No |

Exit codes: `0` OK, `1` WARN, `2` BLOCK. Made for hooks and CI.

Options: `--cwd DIR` (working directory for the simulation), `--json`, `--max-files N` and `--max-bytes N` (override the block thresholds), `--env KEY=VALUE` (repeatable, overrides an environment variable for expansion). Options must come first, then the command words.

## What it simulates, and what it flags

Simulated, with real targets measured on disk:

| Verb | What it measures |
|---|---|
| `rm` | Every resolved target, including globs and empty-var expansion to `/` |
| `mv` | Overwritten destinations, including overwrite chains across `&&` |
| `cp` | Overwritten destinations, directories without `-r` noted |
| `find -delete`, `find -exec rm` | Every file matching the name/type predicates |
| `git clean` | Untracked files that would be deleted (`-d`, `-x` honoured) |
| `truncate` | Files that would be resized |
| `dd of=` | The output file, and a block device target always blocks |
| `shred` | Files that would be overwritten, and removed with `-u` |
| `>`, `>>` | `>` truncates its target, `>>` only appends |

Flagged, not simulated, always BLOCK:

| Command | Why it is flagged, not simulated |
|---|---|
| `aws s3 rm --recursive` | Cloud objects, no local filesystem to measure |
| `kubectl delete` | Cluster objects, no local filesystem to measure |
| `terraform destroy` | Infrastructure, no local filesystem to measure |
| `psql ... DROP ...`, `dropdb` | Database objects, no local filesystem to measure |

Verdict thresholds: WARN at 10 files or 100 MB, BLOCK at 100 files or 1 GB, BLOCK on any git-tracked target, on the home directory, on the filesystem root, on a dd to a device, and on anything unresolvable. Override the file and byte thresholds with `--max-files` and `--max-bytes`.

A census is capped at 10,000 files and 10 GiB per target, so a strike on `/` reports in about a second instead of walking the whole filesystem. Capped targets are marked `(census capped)` in the output.

## Install

There is nothing to install.

```sh
# copy one file, that is the whole setup
curl -O https://raw.githubusercontent.com/trinathone/blastradius/main/blastradius.py
python3 blastradius.py rm -rf tests/ patches/ plan/ ~/
```

Needs Python 3.10 or newer. It never opens a network connection, which you can verify by reading it: it is one file, and it is short enough to audit.

## Claude Code hook

Save this as a PreToolUse hook in `.claude/settings.json` to block destructive Bash calls before they run:

```json
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "Bash",
        "hooks": [
          {
            "type": "command",
            "command": "python3 /path/to/blastradius.py --hook"
          }
        ]
      }
    ]
  }
}
```

The hook reads the PreToolUse event from stdin, simulates the command, and prints a hook response: `permissionDecision` is `deny` (exit 2, the call is blocked) on BLOCK, `allow` (exit 0) on OK and WARN. WARN allows the call but names the risk in the reason. Non-Bash tools are allowed through untouched. If the hook event carries a `cwd` field, the simulation runs in that directory.

## Honest limitations

- It simulates a defined POSIX subset (`&&`, `;`, `|`, redirects, subshells, quoting). A command outside that subset is a parse error, which blocks.
- It does not execute the command, so a command whose danger depends on runtime state it cannot see is flagged unresolvable and blocks rather than guessed at.
- Windows paths are out of scope. Windows short-name (8.3) forms are pattern-flagged as unresolvable-dangerous.
- Pattern-tier flags are string-level, not simulated. They block because the blast radius cannot be measured locally, not because it was.
- `git clean` detection needs git on PATH and a real repo.
- A census cap means very large targets report an upper bound, not an exact count. The verdict is unaffected: a capped target already exceeds the block threshold.
- `dd of=/dev/stdout` is treated as harmless. A real device target is not.

## Tests

52 tests, standard library `unittest`, including expansion edge cases, five replayed incident fixtures (each must BLOCK), a never-modifies property test (a fixture tree is hashed before and after a batch of simulations and must be identical), CLI exit codes, the hook adapter, and the pattern flags.

```sh
python3 -m unittest discover -s tests
python3 blastradius.py rm -rf /   # BLOCK, and / is still there
```

## The one-sentence version

Permission systems ask whether a command looks dangerous. This one measures what it would actually destroy.

If it catches one bad `rm` before it runs, star the repo so the next person finds the tool before their home directory does.
