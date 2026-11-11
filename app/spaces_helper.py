"""Answers for the native window's spaces, from the editor's own code (so there is one set of rules).

    spaces_helper.py where          the notes folder notesdir.resolve() gives, and where it came from
    spaces_helper.py clean PATH     is PATH a usable notes folder? (notesdir.clean, with the editor's wording)
    spaces_helper.py record PATH    make PATH the notes folder for the editor, the command and the updater
    spaces_helper.py tree DIR       the notes in DIR as the editor lists them, as a tree
    spaces_helper.py running        is a Law Notes editor already open on this Mac?

Every answer is one line or block of JSON on stdout. Nothing here moves, copies or deletes a note.
"""
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
sys.path.insert(0, HERE)
import notesdir  # noqa: E402


def natural(name):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]


def refusal(value):
    """The editor's own words (notesdir.record's) for a folder it will not use."""
    return f"{value!r} isn't a usable notes folder"


def tree(folder):
    if not os.path.isdir(folder):
        return {"missing": True, "children": []}
    os.environ["LAWNOTES_DIR"] = folder
    import lawnotes  # after LAWNOTES_DIR: the editor reads its notes folder when it is imported
    listed = lawnotes.App.list_notes(None)  # (mtime, relative path, path): the editor's rules for what is a note
    root = {"name": "", "kind": "folder", "rel": "", "children": []}
    folders = {"": root}
    for _mtime, rel, path in listed:
        parts = rel.split(os.sep)
        parent = ""
        for part in parts[:-1]:
            here = os.path.join(parent, part) if parent else part
            if here not in folders:
                node = {"name": part, "kind": "folder", "rel": here, "children": []}
                folders[parent]["children"].append(node)
                folders[here] = node
            parent = here
        base, _ext = os.path.splitext(parts[-1])
        folders[parent]["children"].append({"name": base, "kind": "note", "rel": rel, "path": path})

    def order(node):
        kids = node.get("children", [])
        kids.sort(key=lambda k: (k["kind"] != "folder", natural(k["name"])))
        for k in kids:
            order(k)
    order(root)
    return {"missing": False, "children": root["children"]}


def elapsed(text):
    """Seconds in ps's [[dd-]hh:]mm:ss."""
    days, _, clock = text.rpartition("-")
    seconds = 0
    for part in clock.split(":"):
        seconds = seconds * 60 + int(part)
    return seconds + (int(days) * 86400 if days else 0)


def running():
    """Whether an editor is open on this Mac. The record running.json (the same file the `lawnotes` command
    reads) names a process; it counts only if that process is alive, is a Python, and started no later than
    the moment the record was written (so a pid the system has handed to something else since does not count).
    Only the process's name and age are asked for, never its arguments."""
    record = os.path.join(os.path.expanduser("~"), ".cache", "lawnotes", "running.json")
    try:
        with open(record) as f:
            info = json.load(f)
        pid, written = int(info["pid"]), float(info["started"])
        os.kill(pid, 0)
        out = subprocess.run(["ps", "-o", "etime=,comm=", "-p", str(pid)], capture_output=True, text=True,
                             env={"LC_ALL": "C", "PATH": "/bin:/usr/bin"}).stdout.strip()
        age, name = out.split(None, 1)
        alive_for = elapsed(age)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {"running": False}
    if "python" not in os.path.basename(name).lower() or alive_for < time.time() - written - 2:
        return {"running": False}
    return {"running": True, "pid": pid, "terminal": str(info.get("terminal", "")), "pane": str(info.get("pane", ""))}


def main(argv):
    cmd = argv[0] if argv else ""
    if cmd == "where":
        folder, source = notesdir.resolve()
        out = {"folder": folder, "source": source}
    elif cmd == "clean" and len(argv) == 2:
        path = notesdir.clean(argv[1])
        out = {"ok": True, "path": path} if path else {"ok": False, "reason": refusal(argv[1])}
    elif cmd == "record" and len(argv) == 2:
        try:
            out = {"ok": True, "path": notesdir.record(argv[1])}
        except ValueError as e:
            out = {"ok": False, "reason": str(e)}
        except OSError as e:
            out = {"ok": False, "reason": f"couldn't write the record: {e.strerror}"}
    elif cmd == "tree" and len(argv) == 2:
        out = tree(argv[1])
    elif cmd == "running" and len(argv) == 1:
        out = running()
    else:
        print(__doc__, file=sys.stderr)
        return 2
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
