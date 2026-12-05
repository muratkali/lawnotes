#!/usr/bin/env python3
"""Validate and update Law Notes for Mac's Sparkle 2 appcast.xml (stdlib-only, Python 3.9+)."""
import argparse
import base64
import binascii
import email.utils
import html
import os
import re
import sys
import xml.etree.ElementTree as ET

APPCAST_URL = "https://raw.githubusercontent.com/muratkali/lawnotes/main/mac/appcast.xml"
RELEASE_BASE = "https://github.com/muratkali/lawnotes/releases/download"
SPARKLE_NS = "http://www.andymatuschak.org/xml-namespaces/sparkle"
DC_NS = "http://purl.org/dc/elements/1.1/"

SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
MACOS_VER_RE = re.compile(r"^\d+\.\d+(?:\.\d+)?$")


def _sp(name):
    return f"{{{SPARKLE_NS}}}{name}"


def _valid_b64_bytes(text, expected_len):
    if not isinstance(text, str):
        return False
    cleaned = "".join(text.split())
    if not cleaned:
        return False
    try:
        raw = base64.b64decode(cleaned.encode("ascii"), validate=True)
    except (UnicodeEncodeError, binascii.Error, ValueError):
        return False
    return len(raw) == expected_len


def valid_ed_public_key(text):
    """True when text is a strict base64-encoded 32-byte Ed25519 public key."""
    return _valid_b64_bytes(text, 32)


def valid_ed_signature(text):
    """True when text is a strict base64-encoded 64-byte Ed25519 signature."""
    return _valid_b64_bytes(text, 64)


def parse_semver(version):
    """Parse X.Y.Z into (int, int, int), or raise ValueError."""
    if not isinstance(version, str):
        raise ValueError(f"invalid version: {version!r}")
    m = SEMVER_RE.fullmatch(version.strip())
    if not m:
        raise ValueError(f"version must look like X.Y.Z, got {version!r}")
    return tuple(int(part) for part in m.groups())


def parse_macos_version(version):
    if not isinstance(version, str) or not MACOS_VER_RE.fullmatch(version.strip()):
        raise ValueError(f"minimum macOS version must look like X.Y or X.Y.Z, got {version!r}")
    return version.strip()


def _parse_tree(path):
    try:
        tree = ET.parse(path)
    except (OSError, ET.ParseError) as exc:
        raise ValueError(f"cannot read appcast {path}: {exc}") from exc
    root = tree.getroot()
    if root.tag != "rss" or root.attrib.get("version") != "2.0":
        raise ValueError("appcast root must be <rss version=\"2.0\">")
    channels = root.findall("channel")
    if len(channels) != 1:
        raise ValueError("appcast must contain exactly one <channel>")
    return tree, channels[0]


def validate_appcast(path):
    """Validate an appcast XML file and return sorted version tuples found in it."""
    _, channel = _parse_tree(path)
    versions = []
    for idx, item in enumerate(channel.findall("item"), 1):
        ver_el = item.find(_sp("version"))
        short_el = item.find(_sp("shortVersionString"))
        min_el = item.find(_sp("minimumSystemVersion"))
        if ver_el is None or not (ver_el.text or "").strip():
            raise ValueError(f"item {idx}: missing sparkle:version")
        if short_el is None or not (short_el.text or "").strip():
            raise ValueError(f"item {idx}: missing sparkle:shortVersionString")
        if min_el is None or not (min_el.text or "").strip():
            raise ValueError(f"item {idx}: missing sparkle:minimumSystemVersion")
        ver_str = ver_el.text.strip()
        short_str = short_el.text.strip()
        ver_tuple = parse_semver(ver_str)
        if short_str != ver_str:
            raise ValueError(f"item {idx}: sparkle:shortVersionString {short_str!r} != sparkle:version {ver_str!r}")
        parse_macos_version(min_el.text)
        enclosure = item.find("enclosure")
        if enclosure is None:
            raise ValueError(f"item {idx}: missing <enclosure>")
        url = (enclosure.attrib.get("url") or "").strip()
        if not url.startswith("https://"):
            raise ValueError(f"item {idx}: enclosure url must use https://, got {url!r}")
        length_str = (enclosure.attrib.get("length") or "").strip()
        if not length_str.isdigit() or int(length_str) <= 0:
            raise ValueError(f"item {idx}: enclosure length must be a positive integer, got {length_str!r}")
        if enclosure.attrib.get("type") != "application/octet-stream":
            raise ValueError(f"item {idx}: enclosure type must be application/octet-stream")
        sig = enclosure.attrib.get(_sp("edSignature"), "")
        if not valid_ed_signature(sig):
            raise ValueError(f"item {idx}: invalid sparkle:edSignature")
        versions.append(ver_tuple)
    return sorted(versions)


def check_next_version(path, version):
    """Validate appcast and ensure version is strictly newer than every existing item."""
    target = parse_semver(version)
    existing = validate_appcast(path)
    if existing and target <= existing[-1]:
        latest = ".".join(map(str, existing[-1]))
        raise ValueError(f"appcast already contains {latest} (>= {version})")
    return target


def extract_changelog_notes(notes_path, version):
    """Extract the `## X.Y.Z` section from CHANGELOG.md and render safe HTML."""
    with open(notes_path, encoding="utf-8") as f:
        lines = f.read().splitlines()
    heading = f"## {version}"
    capture = False
    section = []
    for line in lines:
        if line == heading or line.startswith(heading + " "):
            capture = True
            continue
        if capture and line.startswith("## "):
            break
        if capture:
            section.append(line)
    parts = []
    bullets = []
    for raw in section:
        stripped = raw.strip()
        if not stripped:
            if bullets:
                parts.append("<ul>" + "".join(f"<li>{b}</li>" for b in bullets) + "</ul>")
                bullets = []
            continue
        if stripped.startswith("- "):
            bullets.append(html.escape(stripped[2:].strip(), quote=False))
        else:
            if bullets:
                parts.append("<ul>" + "".join(f"<li>{b}</li>" for b in bullets) + "</ul>")
                bullets = []
            parts.append(f"<p>{html.escape(stripped, quote=False)}</p>")
    if bullets:
        parts.append("<ul>" + "".join(f"<li>{b}</li>" for b in bullets) + "</ul>")
    return "\n".join(parts)


def add_item(path, version, ed_signature, dmg_path=None, length=None, minimum_macos="12.0",
             notes_file=None, url=None):
    """Validate inputs, prepend a new <item> to channel, and write atomically."""
    parse_semver(version)
    min_os = parse_macos_version(minimum_macos)
    sig = "".join(ed_signature.split())
    if not valid_ed_signature(sig):
        raise ValueError("ed-signature must be a valid 64-byte base64 Ed25519 signature")
    if dmg_path is not None:
        if not os.path.isfile(dmg_path):
            raise ValueError(f"dmg file not found: {dmg_path}")
        byte_len = os.path.getsize(dmg_path)
    elif length is not None:
        byte_len = int(length)
    else:
        raise ValueError("either --dmg or --length is required")
    if byte_len <= 0:
        raise ValueError(f"length must be positive, got {byte_len}")
    enclosure_url = (url or f"{RELEASE_BASE}/mac-v{version}/Law-Notes-{version}.dmg").strip()
    if not enclosure_url.startswith("https://"):
        raise ValueError(f"url must start with https://, got {enclosure_url!r}")

    check_next_version(path, version)
    tree, channel = _parse_tree(path)

    item = ET.Element("item")
    title = ET.SubElement(item, "title")
    title.text = f"Version {version}"
    pub_date = ET.SubElement(item, "pubDate")
    pub_date.text = email.utils.formatdate(usegmt=False)
    sp_ver = ET.SubElement(item, _sp("version"))
    sp_ver.text = version
    sp_short = ET.SubElement(item, _sp("shortVersionString"))
    sp_short.text = version
    sp_min = ET.SubElement(item, _sp("minimumSystemVersion"))
    sp_min.text = min_os

    if notes_file:
        rendered = extract_changelog_notes(notes_file, version)
        if rendered:
            desc = ET.SubElement(item, "description")
            desc.text = rendered

    ET.SubElement(item, "enclosure", {
        "url": enclosure_url,
        "length": str(byte_len),
        "type": "application/octet-stream",
        _sp("edSignature"): sig,
    })

    # Prepend before existing <item> elements (after channel metadata).
    children = list(channel)
    insert_at = next((i for i, el in enumerate(children) if el.tag == "item"), len(children))
    channel.insert(insert_at, item)

    ET.register_namespace("sparkle", SPARKLE_NS)
    ET.register_namespace("dc", DC_NS)
    ET.indent(tree, space="  ")

    tmp = path + ".tmp"
    tree.write(tmp, encoding="utf-8", xml_declaration=True)
    with open(tmp, "ab") as f:
        f.write(b"\n")
    os.replace(tmp, path)
    validate_appcast(path)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Validate and update Sparkle appcast.xml")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_val = sub.add_parser("validate", help="Validate appcast.xml")
    p_val.add_argument("appcast")

    p_chk = sub.add_parser("check", help="Check VERSION is newer than all items in appcast.xml")
    p_chk.add_argument("appcast")
    p_chk.add_argument("version")

    p_key = sub.add_parser("check-key", help="Validate a Sparkle Ed25519 public key file")
    p_key.add_argument("keyfile")

    p_add = sub.add_parser("add", help="Prepend a release item to appcast.xml")
    p_add.add_argument("appcast")
    p_add.add_argument("--version", required=True)
    p_add.add_argument("--ed-signature", required=True)
    p_add.add_argument("--dmg")
    p_add.add_argument("--length", type=int)
    p_add.add_argument("--minimum-macos", default="12.0")
    p_add.add_argument("--notes-file")
    p_add.add_argument("--url")

    args = parser.parse_args(argv)
    try:
        if args.cmd == "validate":
            validate_appcast(args.appcast)
        elif args.cmd == "check":
            check_next_version(args.appcast, args.version)
        elif args.cmd == "check-key":
            with open(args.keyfile, encoding="utf-8") as f:
                key_text = f.read().strip()
            if not valid_ed_public_key(key_text):
                raise ValueError(f"invalid Sparkle Ed25519 public key in {args.keyfile}")
        elif args.cmd == "add":
            add_item(
                args.appcast,
                version=args.version,
                ed_signature=args.ed_signature,
                dmg_path=args.dmg,
                length=args.length,
                minimum_macos=args.minimum_macos,
                notes_file=args.notes_file,
                url=args.url,
            )
    except (OSError, ValueError) as exc:
        print(f"appcast.py: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
