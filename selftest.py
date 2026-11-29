#!/usr/bin/env python3
"""selftest - built-in test suite for rewindseal.

Builds fixture trees in temporary directories, runs rewindseal.py
against them as a subprocess, and checks exit codes, status/diff
verdicts, byte-for-byte rewinds, rewind undo (pre-rewind marks),
blob deduplication, tamper refusal (flipped blob bytes, edited
marks.json), skipped oversized files, excludes, and confirmation
safety. Pure standard library. Exits non-zero on any failure.
"""

import hashlib
import json
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
TOOL = os.path.join(HERE, "rewindseal.py")

RESULTS = []


def check(name, condition, extra=""):
    RESULTS.append((name, bool(condition)))
    print("%s %s %s" % ("ok  " if condition else "FAIL", name, extra))


def run(*argv, stdin=""):
    return subprocess.run([sys.executable, TOOL, *argv],
                          capture_output=True, text=True, input=stdin)


def write(base, rel, data):
    path = os.path.join(base, *rel.split("/"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    mode = "wb" if isinstance(data, bytes) else "w"
    with open(path, mode) as fh:
        fh.write(data)


def tree_hashes(base):
    """Independent {relpath: sha256} of the tree, store excluded."""
    out = {}
    for root, dirs, names in os.walk(base):
        dirs[:] = [d for d in dirs if d != ".rewindseal"]
        for name in names:
            path = os.path.join(root, name)
            rel = os.path.relpath(path, base).replace(os.sep, "/")
            with open(path, "rb") as fh:
                out[rel] = hashlib.sha256(fh.read()).hexdigest()
    return out


def load_marks(base):
    with open(os.path.join(base, ".rewindseal", "marks.json"),
              encoding="utf-8") as fh:
        return json.load(fh)


def blob_count(base):
    bdir = os.path.join(base, ".rewindseal", "blobs")
    return len(os.listdir(bdir)) if os.path.isdir(bdir) else 0


APP_V1 = "print('hello v1')\n"
APP_V2 = "print('hello v2 - agent edit')\n"
APP_V3 = "print('hello v3 - went wrong')\n"
NOTES = "remember the milk\n"
INNER = "nested file\n"
BINARY = bytes(range(256))


def make_fixture(base):
    write(base, "app.py", APP_V1)
    write(base, "notes.txt", NOTES)
    write(base, "sub/inner.txt", INNER)
    write(base, "blob.bin", BINARY)


def main():
    # ------------------------------------------------ main session flow
    with tempfile.TemporaryDirectory() as tmp:
        work = os.path.join(tmp, "work")
        os.makedirs(work)
        make_fixture(work)
        original = tree_hashes(work)

        proc = run("begin", "--dir", work, "--label", "before agent")
        marks = load_marks(work)
        check("begin creates store + mark m1, exit 0",
              proc.returncode == 0 and len(marks["marks"]) == 1
              and marks["marks"][0]["id"] == "m1"
              and len(marks["marks"][0]["files"]) == 4)

        proc = run("status", "--dir", work)
        check("status right after begin is CLEAN, exit 0",
              proc.returncode == 0 and "CLEAN" in proc.stdout)

        proc = run("begin", "--dir", work)
        check("begin twice refuses, exit 2", proc.returncode == 2)

        # The agent works: one change, one addition, one deletion.
        write(work, "app.py", APP_V2)
        write(work, "new.py", "print('new module')\n")
        os.remove(os.path.join(work, "notes.txt"))

        proc = run("status", "--dir", work)
        out = proc.stdout
        check("status reports CHANGES, exit 1",
              proc.returncode == 1 and "CHANGES" in out)
        check("status names CHANGED/ADDED/DELETED files correctly",
              "CHANGED app.py" in out and "ADDED   new.py" in out
              and "DELETED notes.txt" in out)

        proc = run("mark", "--dir", work, "--label", "agent pass 1")
        marks = load_marks(work)
        check("mark creates m2 and reports +1 ~1 -1 vs m1",
              proc.returncode == 0 and len(marks["marks"]) == 2
              and "+1 added, ~1 changed, -1 deleted" in proc.stdout)

        proc = run("diff", "--dir", work, "--from", "m1", "--to", "m2")
        changed_paths = [ln.split(None, 1)[1] for ln in
                         proc.stdout.splitlines()
                         if ln.startswith(("  ADDED", "  CHANGED",
                                           "  REMOVED"))]
        check("diff m1->m2 lists exactly the 3 touched paths",
              proc.returncode == 0
              and sorted(changed_paths) == ["app.py", "new.py",
                                            "notes.txt"])

        # The session goes wrong; rewind to m1.
        write(work, "app.py", APP_V3)
        pre_rewind_state = tree_hashes(work)
        proc = run("rewind", "--dir", work, "--to", "m1", "--yes")
        marks = load_marks(work)
        check("rewind to m1 exits 0 and creates pre-rewind mark m3",
              proc.returncode == 0 and len(marks["marks"]) == 3
              and marks["marks"][2]["label"] == "pre-rewind to m1")
        check("tree after rewind is byte-identical to the fixture",
              tree_hashes(work) == original)

        # Undo the rewind itself.
        proc = run("rewind", "--dir", work, "--to", "m3", "--yes")
        check("rewind to pre-rewind mark m3 restores that state",
              proc.returncode == 0
              and tree_hashes(work) == pre_rewind_state)

        proc = run("log", "--dir", work)
        check("log lists all marks with seal ok",
              proc.returncode == 0 and "m1" in proc.stdout
              and "m3" in proc.stdout and "SEAL MISMATCH" not in
              proc.stdout)

    # ------------------------------------------------------- no store
    with tempfile.TemporaryDirectory() as tmp:
        proc = run("status", "--dir", tmp)
        check("status without a store exits 2", proc.returncode == 2)
        proc = run("mark", "--dir", tmp)
        check("mark without a store exits 2", proc.returncode == 2)

    # --------------------------------------------------------- dedup
    with tempfile.TemporaryDirectory() as tmp:
        work = os.path.join(tmp, "work")
        os.makedirs(work)
        write(work, "a.txt", "same content\n")
        write(work, "b.txt", "same content\n")
        write(work, "c.txt", "different\n")
        run("begin", "--dir", work)
        n1 = blob_count(work)
        proc = run("mark", "--dir", work, "--label", "no changes")
        check("identical contents share one blob (3 files, 2 blobs)",
              n1 == 2)
        check("marking an unchanged tree adds no new blobs",
              proc.returncode == 0 and blob_count(work) == n1)

    # ------------------------------------------------- tampered blob
    with tempfile.TemporaryDirectory() as tmp:
        work = os.path.join(tmp, "work")
        os.makedirs(work)
        make_fixture(work)
        run("begin", "--dir", work)
        write(work, "app.py", APP_V2)
        run("mark", "--dir", work)
        before = tree_hashes(work)
        # Corrupt the blob that holds the ORIGINAL app.py bytes.
        marks = load_marks(work)
        want = marks["marks"][0]["files"]["app.py"]["sha256"]
        blob = os.path.join(work, ".rewindseal", "blobs", want)
        with open(blob, "r+b") as fh:
            fh.write(b"X")
        proc = run("rewind", "--dir", work, "--to", "m1", "--yes")
        check("rewind needing a corrupted blob refuses, exit 2",
              proc.returncode == 2 and "TAMPERED" in proc.stderr)
        check("tree is untouched after the refused rewind",
              tree_hashes(work) == before)

    # ----------------------------------------------- tampered marks
    with tempfile.TemporaryDirectory() as tmp:
        work = os.path.join(tmp, "work")
        os.makedirs(work)
        make_fixture(work)
        run("begin", "--dir", work)
        mpath = os.path.join(work, ".rewindseal", "marks.json")
        marks = load_marks(work)
        marks["marks"][0]["files"]["app.py"]["sha256"] = "0" * 64
        with open(mpath, "w", encoding="utf-8") as fh:
            json.dump(marks, fh, indent=2, sort_keys=True)
        proc = run("status", "--dir", work)
        check("edited marks.json -> status exits 2 STORE TAMPERED",
              proc.returncode == 2 and "STORE TAMPERED" in proc.stderr)

    # -------------------------------------------------------- skipped
    with tempfile.TemporaryDirectory() as tmp:
        work = os.path.join(tmp, "work")
        os.makedirs(work)
        write(work, "small.txt", "tiny\n")
        write(work, "big.bin", b"B" * 20)
        proc = run("begin", "--dir", work, "--max-size", "10")
        marks = load_marks(work)
        check("oversized file is listed as skipped at begin",
              proc.returncode == 0
              and marks["marks"][0]["skipped"] == ["big.bin"]
              and "big.bin" not in marks["marks"][0]["files"])
        write(work, "big.bin", b"C" * 20)
        proc = run("status", "--dir", work)
        check("changing a skipped file keeps status CLEAN",
              proc.returncode == 0 and "CLEAN" in proc.stdout)
        write(work, "small.txt", "changed\n")
        run("mark", "--dir", work)
        proc = run("rewind", "--dir", work, "--to", "m1", "--yes")
        with open(os.path.join(work, "big.bin"), "rb") as fh:
            big_now = fh.read()
        check("rewind never deletes or restores a skipped file",
              proc.returncode == 0 and big_now == b"C" * 20)

    # -------------------------------------------------------- exclude
    with tempfile.TemporaryDirectory() as tmp:
        work = os.path.join(tmp, "work")
        os.makedirs(work)
        write(work, "code.py", "x = 1\n")
        run("begin", "--dir", work, "--exclude", "*.log")
        write(work, "debug.log", "noisy\n")
        proc = run("status", "--dir", work)
        marks = load_marks(work)
        check("excluded *.log files are never tracked",
              proc.returncode == 0 and "CLEAN" in proc.stdout
              and "debug.log" not in marks["marks"][0]["files"])

    # --------------------------------------------- confirmation safety
    with tempfile.TemporaryDirectory() as tmp:
        work = os.path.join(tmp, "work")
        os.makedirs(work)
        make_fixture(work)
        run("begin", "--dir", work)
        write(work, "app.py", APP_V2)
        before = tree_hashes(work)
        proc = run("rewind", "--dir", work, "--to", "m1", stdin="")
        check("rewind without --yes and EOF on stdin aborts, exit 2",
              proc.returncode == 2 and "aborted" in proc.stdout)
        check("aborted rewind leaves the tree unchanged",
              tree_hashes(work) == before)

    failed = [name for name, ok in RESULTS if not ok]
    print("selftest: %d/%d passed"
          % (len(RESULTS) - len(failed), len(RESULTS)))
    if failed:
        print("failed: %s" % "; ".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
