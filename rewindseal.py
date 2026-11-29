#!/usr/bin/env python3
"""rewindseal - a time machine for AI-agent work sessions.

An AI coding agent (or a human) edits dozens of files in one session.
When the result goes wrong, there is usually no selective way back -
and outside a git repository there is no way back at all. rewindseal
keeps snapshots of a folder, called marks, in a local content-
addressed store, reports exactly what changed since any mark, and
restores the folder byte-for-byte to any earlier mark. Rewinds are
themselves undoable: before a rewind touches the tree, the current
state is saved as a new "pre-rewind" mark.

The store lives at <dir>/.rewindseal/:

  blobs/<sha256>  file contents, stored once per unique hash
                  (content-addressed, deduplicated)
  marks.json      the marks: {id, label, created_at,
                  files: {relpath: {sha256, size}}, skipped, seal}

Each mark is sealed: seal = sha256 over the canonical JSON of
{id, label, files, skipped}. created_at is recorded but NOT sealed,
so a clock change alone never invalidates a mark. Before status or
rewind trusts a mark, its seal is recomputed; before a rewind
touches the tree, every blob it needs is re-hashed. Any mismatch is
a hard refusal (exit 2) with the tree left untouched.

Paths are always POSIX-style relative paths. The store itself,
.git and __pycache__ are always excluded; --exclude GLOB adds
fnmatch patterns; files larger than --max-size (default 100 MB)
are listed as skipped - tracked by name, never copied, never
restorable, and never deleted by a rewind.

Exit codes: begin/mark/log/diff 0 = ok, 2 = usage error or no
store; status 0 = CLEAN, 1 = CHANGES, 2 = error / tampered store;
rewind 0 = restored, 2 = refused (tampered store, unknown mark, or
no confirmation).
"""

import argparse
import datetime
import fnmatch
import hashlib
import json
import os
import subprocess
import sys

VERSION = "1.0.0"

STORE_NAME = ".rewindseal"
MARKS_NAME = "marks.json"
DEFAULT_MAX_SIZE = 100 * 1024 * 1024
ALWAYS_EXCLUDE_DIRS = {STORE_NAME, ".git", "__pycache__"}


class UsageError(Exception):
    """A usage or safety refusal (exit 2)."""


# ------------------------------------------------------------ small helpers

def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def canonical(obj):
    """Canonical JSON bytes used for seals: sorted keys, compact."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def now_iso():
    return datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def human_size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return "%d %s" % (n, unit) if unit == "B" else "%.1f %s" % (n, unit)
        n = n / 1024.0


# ------------------------------------------------------------------- store

def store_dir(base):
    return os.path.join(base, STORE_NAME)


def blobs_dir(base):
    return os.path.join(store_dir(base), "blobs")


def marks_path(base):
    return os.path.join(store_dir(base), MARKS_NAME)


def require_store(base):
    if not os.path.isfile(marks_path(base)):
        raise UsageError(
            "no rewindseal store at %s - run `rewindseal begin` first"
            % store_dir(base))


def load_marks(base):
    require_store(base)
    try:
        with open(marks_path(base), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        raise UsageError("cannot read %s: %s" % (marks_path(base), exc))
    if not isinstance(data, dict) or not isinstance(
            data.get("marks"), list):
        raise UsageError("%s is malformed" % marks_path(base))
    return data


def save_marks(base, data):
    with open(marks_path(base), "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, sort_keys=True)
        fh.write("\n")


def mark_seal(mark):
    payload = {
        "id": mark["id"],
        "label": mark["label"],
        "files": mark["files"],
        "skipped": mark["skipped"],
    }
    return sha256_bytes(canonical(payload))


def verify_mark(mark):
    """True if the mark's stored seal matches its contents."""
    return mark.get("seal") == mark_seal(mark)


def find_mark(data, mark_id):
    for mark in data["marks"]:
        if mark["id"] == mark_id:
            return mark
    raise UsageError("no such mark: %s (have: %s)"
                     % (mark_id,
                        ", ".join(m["id"] for m in data["marks"])))


def next_mark_id(data):
    return "m%d" % (len(data["marks"]) + 1)


# -------------------------------------------------------------- tree scans

def is_excluded(rel, excludes):
    parts = rel.split("/")
    if any(part in ALWAYS_EXCLUDE_DIRS for part in parts):
        return True
    return any(fnmatch.fnmatch(rel, pat) for pat in excludes)


def scan_tree(base, excludes, max_size):
    """Scan the tree. Returns (files, skipped).

    files:   {posix relpath: {"sha256": ..., "size": ...}}
    skipped: [posix relpath] for files over the size cap.
    Symlinks and other non-regular files are ignored entirely.
    """
    files, skipped = {}, []
    for root, dirs, names in os.walk(base):
        dirs.sort()
        rel_root = os.path.relpath(root, base)
        keep = []
        for d in dirs:
            rel = d if rel_root == "." else rel_root + "/" + d
            rel = rel.replace(os.sep, "/")
            if not is_excluded(rel, excludes):
                keep.append(d)
        dirs[:] = keep
        for name in sorted(names):
            path = os.path.join(root, name)
            rel = name if rel_root == "." else rel_root + "/" + name
            rel = rel.replace(os.sep, "/")
            if is_excluded(rel, excludes):
                continue
            if os.path.islink(path) or not os.path.isfile(path):
                continue
            try:
                size = os.path.getsize(path)
            except OSError:
                continue
            if size > max_size:
                skipped.append(rel)
                continue
            files[rel] = {"sha256": sha256_file(path), "size": size}
    skipped.sort()
    return files, skipped


def diff_maps(before, after):
    """Diff two files-maps. Returns (added, changed, deleted), sorted.

    added:   paths in after only
    changed: [(path, old_entry, new_entry)] in both, hash differs
    deleted: paths in before only
    """
    added = sorted(set(after) - set(before))
    deleted = sorted(set(before) - set(after))
    changed = sorted(
        (p, before[p], after[p]) for p in set(before) & set(after)
        if before[p]["sha256"] != after[p]["sha256"])
    return added, changed, deleted


def store_blobs(base, files):
    """Copy any not-yet-stored file contents into the blob store."""
    bdir = blobs_dir(base)
    os.makedirs(bdir, exist_ok=True)
    added = 0
    for rel, entry in files.items():
        blob = os.path.join(bdir, entry["sha256"])
        if not os.path.exists(blob):
            src = os.path.join(base, *rel.split("/"))
            tmp = blob + ".tmp"
            with open(src, "rb") as fin, open(tmp, "wb") as fout:
                for chunk in iter(lambda: fin.read(1024 * 1024), b""):
                    fout.write(chunk)
            os.replace(tmp, blob)
            added += 1
    return added


def take_mark(base, data, label, excludes, max_size):
    """Scan the tree, store new blobs, append and save a new mark."""
    files, skipped = scan_tree(base, excludes, max_size)
    store_blobs(base, files)
    mark = {
        "id": next_mark_id(data),
        "label": label,
        "created_at": now_iso(),
        "files": files,
        "skipped": skipped,
    }
    mark["seal"] = mark_seal(mark)
    data["marks"].append(mark)
    save_marks(base, data)
    return mark


def change_counts(prev_mark, mark):
    if prev_mark is None:
        return len(mark["files"]), 0, 0
    added, changed, deleted = diff_maps(prev_mark["files"],
                                        mark["files"])
    return len(added), len(changed), len(deleted)


# ------------------------------------------------------------------- begin

def run_begin(args):
    base = args.dir
    if os.path.exists(store_dir(base)):
        raise UsageError(
            "store already exists at %s - use `mark` to add a "
            "snapshot, `rewind` to go back, or delete the store "
            "folder to start over" % store_dir(base))
    if not os.path.isdir(base):
        raise UsageError("not a directory: %s" % base)
    os.makedirs(blobs_dir(base))
    data = {
        "tool": "rewindseal",
        "version": VERSION,
        "excludes": list(args.exclude),
        "max_size": args.max_size,
        "marks": [],
    }
    save_marks(base, data)
    mark = take_mark(base, data, args.label or "begin",
                     args.exclude, args.max_size)
    print("rewindseal %s - begin" % VERSION)
    print("  dir:     %s" % base)
    print("  store:   %s" % store_dir(base))
    print("  mark:    %s (%s) - %d file(s) snapshot"
          % (mark["id"], mark["label"], len(mark["files"])))
    for rel in mark["skipped"]:
        print("  skipped: %s (over %s cap, not stored)"
              % (rel, human_size(args.max_size)))
    print("  seal:    %s" % mark["seal"][:16])
    return 0


# -------------------------------------------------------------------- mark

def run_mark(args):
    base = args.dir
    data = load_marks(base)
    prev = data["marks"][-1] if data["marks"] else None
    mark = take_mark(base, data, args.label or "",
                     data.get("excludes", []),
                     data.get("max_size", DEFAULT_MAX_SIZE))
    added, changed, deleted = change_counts(prev, mark)
    print("rewindseal %s - mark" % VERSION)
    print("  dir:     %s" % base)
    print("  mark:    %s (%s) - %d file(s) snapshot"
          % (mark["id"], mark["label"] or "-", len(mark["files"])))
    if prev is not None:
        print("  vs %s:   +%d added, ~%d changed, -%d deleted"
              % (prev["id"], added, changed, deleted))
    print("  seal:    %s" % mark["seal"][:16])
    return 0


# ------------------------------------------------------------------ status

def run_status(args):
    base = args.dir
    data = load_marks(base)
    if not data["marks"]:
        raise UsageError("store has no marks yet")
    latest = data["marks"][-1]
    if not verify_mark(latest):
        print("error: STORE TAMPERED - seal mismatch on mark %s; "
              "refusing to trust the store" % latest["id"],
              file=sys.stderr)
        return 2
    files, _skipped = scan_tree(base, data.get("excludes", []),
                                 data.get("max_size", DEFAULT_MAX_SIZE))
    added, changed, deleted = diff_maps(latest["files"], files)
    print("rewindseal %s - status" % VERSION)
    print("  dir:     %s" % base)
    print("  against: %s (%s), %d file(s)"
          % (latest["id"], latest["label"] or "-",
             len(latest["files"])))
    for rel in added:
        print("  ADDED   %s (%s)" % (rel, human_size(files[rel]["size"])))
    for rel, old, new in changed:
        print("  CHANGED %s (%s -> %s)"
              % (rel, human_size(old["size"]), human_size(new["size"])))
    for rel in deleted:
        print("  DELETED %s" % rel)
    if added or changed or deleted:
        print("  verdict: CHANGES (+%d added, ~%d changed, -%d deleted)"
              % (len(added), len(changed), len(deleted)))
        return 1
    print("  verdict: CLEAN (tree matches %s exactly)" % latest["id"])
    return 0


# --------------------------------------------------------------------- log

def run_log(args):
    base = args.dir
    data = load_marks(base)
    print("rewindseal %s - log" % VERSION)
    print("  dir:     %s" % base)
    prev = None
    for mark in data["marks"]:
        ok = "seal ok" if verify_mark(mark) else "SEAL MISMATCH"
        added, changed, deleted = change_counts(prev, mark)
        if prev is None:
            delta = "initial snapshot"
        else:
            delta = "+%d ~%d -%d vs %s" % (added, changed, deleted,
                                           prev["id"])
        print("  %-4s %-19s %-28s %4d file(s)  %-24s %s"
              % (mark["id"], mark["created_at"],
                 (mark["label"] or "-")[:28], len(mark["files"]),
                 delta, ok))
        prev = mark
    if not data["marks"]:
        print("  (no marks yet)")
    return 0


# -------------------------------------------------------------------- diff

def run_diff(args):
    base = args.dir
    data = load_marks(base)
    mark_from = find_mark(data, args.from_mark)
    mark_to = find_mark(data, args.to_mark)
    for mark in (mark_from, mark_to):
        if not verify_mark(mark):
            print("error: STORE TAMPERED - seal mismatch on mark %s"
                  % mark["id"], file=sys.stderr)
            return 2
    added, changed, deleted = diff_maps(mark_from["files"],
                                        mark_to["files"])
    print("rewindseal %s - diff" % VERSION)
    print("  dir:     %s" % base)
    print("  from:    %s (%s)" % (mark_from["id"],
                                  mark_from["label"] or "-"))
    print("  to:      %s (%s)" % (mark_to["id"], mark_to["label"] or "-"))
    for rel in added:
        print("  ADDED   %s" % rel)
    for rel, _old, _new in changed:
        print("  CHANGED %s" % rel)
    for rel in deleted:
        print("  REMOVED %s" % rel)
    if not (added or changed or deleted):
        print("  (no differences)")
    print("  summary: +%d added, ~%d changed, -%d removed"
          % (len(added), len(changed), len(deleted)))
    return 0


# ------------------------------------------------------------------ rewind

def run_rewind(args):
    base = args.dir
    data = load_marks(base)
    target = find_mark(data, args.to)
    if not verify_mark(target):
        print("error: STORE TAMPERED - seal mismatch on mark %s; "
              "tree untouched" % target["id"], file=sys.stderr)
        return 2

    excludes = data.get("excludes", [])
    max_size = data.get("max_size", DEFAULT_MAX_SIZE)
    files, _skipped = scan_tree(base, excludes, max_size)
    added, changed, deleted = diff_maps(target["files"], files)
    # Plan: write = changed + deleted-in-tree (restore), remove = added.
    to_write = sorted([rel for rel, _o, _n in changed] + deleted)
    to_remove = added

    # Verify EVERY blob the restore needs before touching the tree.
    bdir = blobs_dir(base)
    for rel in to_write:
        want = target["files"][rel]["sha256"]
        blob = os.path.join(bdir, want)
        if not os.path.isfile(blob):
            print("error: STORE TAMPERED - blob missing for %s; "
                  "tree untouched" % rel, file=sys.stderr)
            return 2
        if sha256_file(blob) != want:
            print("error: STORE TAMPERED - blob for %s fails its "
                  "hash check; tree untouched" % rel, file=sys.stderr)
            return 2

    print("rewindseal %s - rewind" % VERSION)
    print("  dir:     %s" % base)
    print("  target:  %s (%s), %d file(s)"
          % (target["id"], target["label"] or "-",
             len(target["files"])))
    if not to_write and not to_remove:
        print("  verdict: already identical to %s - nothing to do"
              % target["id"])
        return 0
    print("  plan:    restore %d file(s), remove %d file(s) added "
          "since %s" % (len(to_write), len(to_remove), target["id"]))
    for rel in to_write:
        print("    restore %s" % rel)
    for rel in to_remove:
        print("    remove  %s" % rel)
    print("  note:    the current tree is first saved as a new "
          "pre-rewind mark, so this rewind can itself be undone")

    if not args.yes:
        try:
            answer = input("Proceed with rewind to %s? [y/N] "
                           % target["id"])
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            print("  verdict: aborted - tree unchanged")
            return 2

    # Safety first: snapshot the current tree before touching it.
    pre = take_mark(base, data, "pre-rewind to %s" % target["id"],
                    excludes, max_size)

    for rel in to_write:
        dest = os.path.join(base, *rel.split("/"))
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        blob = os.path.join(bdir, target["files"][rel]["sha256"])
        tmp = dest + ".rewindseal-tmp"
        with open(blob, "rb") as fin, open(tmp, "wb") as fout:
            for chunk in iter(lambda: fin.read(1024 * 1024), b""):
                fout.write(chunk)
        os.replace(tmp, dest)
    for rel in to_remove:
        os.remove(os.path.join(base, *rel.split("/")))
    # Prune directories left empty by removals (never the base itself,
    # never anything inside the store).
    for rel in to_remove:
        parent = os.path.dirname(os.path.join(base, *rel.split("/")))
        while parent != os.path.abspath(base) and \
                os.path.abspath(parent).startswith(
                    os.path.abspath(base) + os.sep):
            try:
                os.rmdir(parent)
            except OSError:
                break
            parent = os.path.dirname(parent)

    print("  pre-rewind mark: %s (rewind to %s undoes this rewind)"
          % (pre["id"], pre["id"]))
    print("  verdict: RESTORED - tree now matches %s byte-for-byte "
          "(%d restored, %d removed)"
          % (target["id"], len(to_write), len(to_remove)))
    return 0


# ------------------------------------------------------------- entry point

def build_parser():
    parser = argparse.ArgumentParser(
        prog="rewindseal",
        description="A time machine for AI-agent work sessions: "
                    "snapshot any folder into sealed, content-"
                    "addressed marks, see exactly what changed, "
                    "and rewind byte-for-byte to any earlier point. "
                    "No LLM, no network, no git required.")
    sub = parser.add_subparsers(dest="command")

    def dir_arg(p):
        p.add_argument("--dir", default=".",
                       help="folder to protect (default: current "
                            "directory)")

    bg = sub.add_parser("begin", help="create the store and take "
                                      "the first mark (m1)")
    dir_arg(bg)
    bg.add_argument("--label", default=None,
                    help="label for the first mark (default: begin)")
    bg.add_argument("--exclude", action="append", default=[],
                    help="fnmatch glob on relative paths to never "
                         "track (repeatable)")
    bg.add_argument("--max-size", type=int, default=DEFAULT_MAX_SIZE,
                    help="files larger than this many bytes are "
                         "listed as skipped, never stored "
                         "(default: 100 MB)")

    mk = sub.add_parser("mark", help="snapshot the current tree as "
                                     "the next mark")
    dir_arg(mk)
    mk.add_argument("--label", default=None, help="label for the mark")

    st = sub.add_parser("status", help="show what changed since the "
                                       "latest mark")
    dir_arg(st)

    lg = sub.add_parser("log", help="list all marks")
    dir_arg(lg)

    df = sub.add_parser("diff", help="list files that differ "
                                     "between two marks")
    dir_arg(df)
    df.add_argument("--from", dest="from_mark", required=True,
                    help="earlier mark id, e.g. m1")
    df.add_argument("--to", dest="to_mark", required=True,
                    help="later mark id, e.g. m2")

    rw = sub.add_parser("rewind", help="restore the tree to a mark "
                                       "(byte-for-byte)")
    dir_arg(rw)
    rw.add_argument("--to", required=True,
                    help="mark id to restore, e.g. m1")
    rw.add_argument("--yes", action="store_true",
                    help="skip the interactive confirmation")

    sub.add_parser("selftest", help="run the built-in test suite")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        if args.command == "begin":
            return run_begin(args)
        if args.command == "mark":
            return run_mark(args)
        if args.command == "status":
            return run_status(args)
        if args.command == "log":
            return run_log(args)
        if args.command == "diff":
            return run_diff(args)
        if args.command == "rewind":
            return run_rewind(args)
    except UsageError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    if args.command == "selftest":
        here = os.path.dirname(os.path.abspath(__file__))
        return subprocess.run(
            [sys.executable, os.path.join(here, "selftest.py")]).returncode
    build_parser().print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
