"""Answers for the native window's spaces, from the editor's own code (so there is one set of rules).

    spaces_helper.py where          the notes folder notesdir.resolve() gives, and where it came from
    spaces_helper.py clean PATH     is PATH a usable notes folder? (notesdir.clean, with the editor's wording)
    spaces_helper.py record PATH    make PATH the notes folder for the editor, the command and the updater
    spaces_helper.py tree DIR       the notes in DIR as the editor lists them, as a tree

Every answer is one line or block of JSON on stdout. Nothing here moves, copies or deletes a note.
"""
import json
import os
import re
import sys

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
    else:
        print(__doc__, file=sys.stderr)
        return 2
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
