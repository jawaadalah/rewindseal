<p align="center">
  <img src="assets/logo.png" alt="rewindseal logo" width="160">
</p>

<h1 align="center">rewindseal</h1>

<p align="center">
  <strong>A time machine for AI-agent work sessions.</strong><br>
  Snapshot any folder before the agent starts. See exactly what it changed.<br>
  Rewind byte-for-byte to any earlier point — and undo the rewind itself.
</p>

<p align="center">
  <img src="https://img.shields.io/badge/python-stdlib%20only-blue" alt="stdlib only">
  <img src="https://img.shields.io/badge/dependencies-0-brightgreen" alt="zero dependencies">
  <img src="https://img.shields.io/badge/LLM-not%20required-brightgreen" alt="no LLM">
  <img src="https://img.shields.io/badge/API%20key-none-brightgreen" alt="no API key">
  <img src="https://img.shields.io/badge/license-Apache--2.0-blue" alt="Apache-2.0">
  <img src="https://img.shields.io/badge/version-1.0.0-orange" alt="v1.0.0">
  <img src="https://img.shields.io/badge/selftest-24%2F24%20passing-brightgreen" alt="selftest">
</p>

---

## What is rewindseal?

An AI coding agent edits dozens of files in one session. When the
result goes wrong, there is usually no selective way back: undo in
the editor covers one file at a time, the agent's own memory of what
it touched is unreliable, and if the folder is not a git repository
there is no history at all.

rewindseal is a single-file, pure-stdlib Python tool that gives any
folder a rewind button. You take a snapshot — a *mark* — before the
session. Afterwards you can list exactly which files were added,
changed or deleted, and restore the folder byte-for-byte to any
mark. No git, no daemon, no watcher process, no LLM.

## How it works

Everything lives in a store folder, `<dir>/.rewindseal/`:

```text
.rewindseal/
  blobs/<sha256>   file contents, stored once per unique hash
  marks.json       the marks: id, label, timestamp, file map, seal
```

**Content-addressed blobs.** Every distinct file content is stored
exactly once, named by its SHA-256. Ten marks of a mostly-unchanged
folder cost little more than one; two files with identical contents
share a single blob.

**Sealed marks.** Each mark records the full file map
(`path → sha256 + size`) and is sealed:

```text
seal = sha256(canonical JSON of {id, label, files, skipped})
```

The timestamp is recorded but deliberately *not* sealed, so a clock
change alone never invalidates history. Before `status`, `diff` or
`rewind` trusts a mark, the seal is recomputed. Before a `rewind`
touches the tree, **every blob it needs is re-hashed** — a corrupted
or edited store is a hard refusal (exit 2) with the tree left
exactly as it was.

**Pre-rewind safety.** A rewind never destroys the present. Before
restoring, rewindseal snapshots the current tree as a new mark
labelled `pre-rewind to mN`. Rewinding to *that* mark undoes the
rewind, byte-for-byte.

**What is never tracked.** The store itself, `.git` and
`__pycache__` are always excluded. `--exclude GLOB` (fnmatch on
relative paths) adds your own patterns at `begin` time. Files larger
than `--max-size` (default 100 MB) are *skipped*: their names are
recorded in the mark's skipped list, so they are tracked as known
gaps — never copied, never reported as changed, and never deleted
or restored by a rewind.

## Quickstart

No installation, no dependencies — just Python 3.10+:

```bash
git clone https://github.com/jawaadalah/rewindseal
cd rewindseal
python3 rewindseal.py selftest        # 24/24 checks, runs in seconds
```

Or install the `rewindseal` command with pip:

```bash
pip install git+https://github.com/jawaadalah/rewindseal
```

The session workflow:

```bash
cd my-project
rewindseal begin --label "before the agent runs"   # mark m1
# ... let the agent (or anyone) work in the folder ...
rewindseal status                                  # what exactly changed?
rewindseal mark --label "agent pass 1"             # mark m2
rewindseal rewind --to m1                          # back to the start,
                                                   # current state kept as m3
rewindseal log                                     # m1, m2, m3 (pre-rewind)
```

Exit codes: `begin` / `mark` / `log` / `diff` 0 = ok, 2 = usage
error or no store; `status` 0 = CLEAN, 1 = CHANGES, 2 = error or
tampered store; `rewind` 0 = restored, 2 = refused (tampered store,
unknown mark, or no confirmation — an interactive rewind reads one
line from stdin, and EOF counts as *no*).

The full selftest suite runs from a repo checkout — after cloning,
run `python3 selftest.py`.

## Demo (real output)

A small project, protected before an agent session (`--dir` omitted;
it defaults to the current folder):

```text
$ rewindseal begin --label "before the agent runs"
rewindseal 1.0.0 - begin
  dir:     .
  store:   ./.rewindseal
  mark:    m1 (before the agent runs) - 3 file(s) snapshot
  seal:    ad93e947849af110
```

The agent edits `src/app.py`, adds `src/helper.py`, deletes
`settings.ini`. The damage, itemised:

```text
$ rewindseal status
rewindseal 1.0.0 - status
  dir:     .
  against: m1 (before the agent runs), 3 file(s)
  ADDED   src/helper.py (28 B)
  CHANGED src/app.py (31 B -> 91 B)
  DELETED settings.ini
  verdict: CHANGES (+1 added, ~1 changed, -1 deleted)
```

The session is marked anyway, then abandoned — rewind to m1:

```text
$ rewindseal mark --label "agent pass 1"
rewindseal 1.0.0 - mark
  mark:    m2 (agent pass 1) - 3 file(s) snapshot
  vs m1:   +1 added, ~1 changed, -1 deleted

$ rewindseal rewind --to m1 --yes
rewindseal 1.0.0 - rewind
  target:  m1 (before the agent runs), 3 file(s)
  plan:    restore 2 file(s), remove 1 file(s) added since m1
    restore settings.ini
    restore src/app.py
    remove  src/helper.py
  note:    the current tree is first saved as a new pre-rewind mark, so this rewind can itself be undone
  pre-rewind mark: m3 (rewind to m3 undoes this rewind)
  verdict: RESTORED - tree now matches m1 byte-for-byte (2 restored, 1 removed)
```

And the whole history, seals verified, in `log`:

```text
$ rewindseal log
rewindseal 1.0.0 - log
  m1   2026-11-29T08:39:28Z before the agent runs           3 file(s)  initial snapshot         seal ok
  m2   2026-11-29T08:39:28Z agent pass 1                    3 file(s)  +1 ~1 -1 vs m1           seal ok
  m3   2026-11-29T08:39:28Z pre-rewind to m1                3 file(s)  +0 ~0 -0 vs m2           seal ok
```

(Output trimmed for display — headers shortened; verdicts, counts
and the seal prefix are the real ones from the run.)

## Honest limits

- **Point-in-time rescans, not a live watcher.** rewindseal compares
  snapshots taken when you run it. It cannot say *who* changed a
  file, and a change that is made and then exactly undone between
  two scans leaves no trace.
- **Skipped files are not restorable.** Files over `--max-size`
  are recorded by name only. A rewind neither restores nor deletes
  them — they are outside the time machine by design.
- **The store lives inside the folder it protects.** Deleting
  `.rewindseal/` deletes the whole history, and the store is not a
  backup: it shares the disk, so it cannot survive disk failure.
- **Not a git replacement.** No branching, no merging, no per-line
  history, no remotes. rewindseal snapshots whole files, coarsely
  and safely, for folders that have no history at all — including
  the many agent sessions that happen outside repositories.
- **Symlinks are ignored.** Only regular files are tracked; a
  symlink and its target are outside the snapshot.

## License

Apache-2.0 — see [LICENSE](LICENSE).
