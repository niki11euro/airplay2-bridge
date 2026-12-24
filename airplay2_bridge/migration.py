"""One-shot private state transfer from a root-staged, checksummed HA backup.

Run before any bridge services. SHA256SUMS detects transfer damage; authority
comes from the operator-only staging directory, not from the checksums.
"""
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys


ROOT = "import-v1"
PENDING = ".import-v1.pending"
MANIFEST = "SHA256SUMS"
DIRS = ("direct-sendspin", "sendspin-test")
LIMITS = {
    "direct-sendspin/default.json": 2048,
    "direct-sendspin/echo.json": 512,
    "direct-sendspin/pairings.json": 256 * 1024,
    "direct-sendspin/player.key": 32,
    "sendspin-test/profile.json": 2048,
    "sendspin-test/player.key": 32,
    "bridge.json": 256 * 1024,
}


def _require(ok):
    if not ok:
        raise ValueError("Invalid or unsafe migration input")


def _directory(stack, name, parent=None, *, private=True):
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    stack.callback(os.close, fd)
    info = os.fstat(fd)
    if private:
        _require(info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700)
    return fd


def _read(parent, name, limit, *, private=True):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=parent), "rb") as f:
        info = os.fstat(f.fileno())
        _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and 0 < info.st_size <= limit)
        if private:
            _require(info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o600)
        data = f.read(limit + 1)
        _require(len(data) == info.st_size)
        return data, info


def _checksums(contents):
    hashes = {}
    for line in contents.decode("ascii").splitlines():
        match = re.fullmatch(r"([0-9a-f]{64}) [ *](?:\./)?(.+)", line)
        _require(match and match[2] in LIMITS and match[2] not in hashes)
        hashes[match[2]] = match[1]
    _require(hashes.keys() == LIMITS.keys())
    return hashes


def _validate(files, options):
    docs = {}
    for path, data in files.items():
        if path.endswith(".key"):
            _require(len(data) == 32)
        else:
            docs[path] = json.loads(data.decode("utf-8"))
            _require(isinstance(docs[path], dict))

    # Store.reconcile would otherwise replace saved UI overrides on first boot.
    bridge = docs["bridge.json"]
    _require(type(bridge["revision"]) is int and bridge["revision"] >= 0)
    for key in ("echo", "radio"):
        _require(bridge["base"][key] == {k: options[key][k] for k in ("name", "latency_ms")})
        device = bridge["devices"][key]
        _require(isinstance(device["name"], str) and type(device["latency_ms"]) is int
                 and -1900 <= device["latency_ms"] <= 2000)
    for key in ("buffer_correction", "buffer_diagnostics", "adaptive_timing"):
        _require(bridge["defaults"][key] is options.get(key, key != "buffer_diagnostics")
                 and type(bridge["settings"][key]) is bool)

    echo = docs["direct-sendspin/echo.json"]
    direct = docs["direct-sendspin/default.json"]
    profile = docs["sendspin-test/profile.json"]
    pairings = docs["direct-sendspin/pairings.json"]
    entities = direct["entities"]
    _require(isinstance(entities, list) and len(entities) == 3
             and entities[:2] == [options["echo"]["entity"], options["radio"]["entity"]]
             and (not options.get("sendspin_entity") or options["sendspin_entity"] == entities[2]))
    _require(direct["version"] == profile["version"] == 1 and direct["echo"] == echo
             and profile["renderer"] == entities[1] and profile["enabled"] is True
             and profile["direct"] is True and direct["codec"] == profile["codec"] == "l16"
             and type(profile["delay_ms"]) is int and 0 <= profile["delay_ms"] <= 3000
             and direct["delay_ms"] == profile["delay_ms"])
    for ident in (echo["client_id"], direct["server"], profile["player"]):
        _require(re.fullmatch(r"[a-zA-Z0-9_-]{43}", ident))
    _require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,62}", echo["service"]))
    record = pairings["records"][echo["client_id"]]
    _require(record["client_id"] == echo["client_id"] and record["psk"] and record["psk_id"])


def _remove(parent, name, original):
    # A replaced entry is not ours to delete. Never recurse, even in cleanup.
    _require(os.path.samestat(original, os.stat(name, dir_fd=parent, follow_symlinks=False)))
    remove = os.rmdir if stat.S_ISDIR(original.st_mode) else os.unlink
    remove(name, dir_fd=parent)


def _slot(folders, path):
    folder, _, name = path.rpartition("/")
    return folders[folder], name


def _write(parent, name, content, undo):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    with os.fdopen(os.open(name, flags, 0o600, dir_fd=parent), "wb") as f:
        undo.callback(_remove, parent, name, os.fstat(f.fileno()))
        f.write(content)
        f.flush()
        os.fsync(f.fileno())


def _install(stack, data, files, manifest):
    # Keep the guard if rollback itself fails. No path is overwritten.
    guard = ExitStack()
    rollback = ExitStack()
    try:
        _write(data, PENDING, manifest, guard)
        os.fsync(data)
        dest = {"": data}
        for folder in DIRS:
            os.mkdir(folder, 0o700, dir_fd=data)
            rollback.callback(_remove, data, folder, os.stat(folder, dir_fd=data, follow_symlinks=False))
            dest[folder] = _directory(stack, folder, data)
        for path, content in files.items():
            _write(*_slot(dest, path), content, rollback)
        for fd in reversed(dest.values()):
            os.fsync(fd)
    except BaseException:
        rollback.close()
        guard.close()
        os.fsync(data)
        raise


def _verify_destination(stack, target, manifest):
    # After an interrupted cleanup, only resume deleting the source when the
    # entire private copy still matches. Never complete or overwrite a partial
    # installation on a later boot.
    folders = {"": target}
    for folder in DIRS:
        folders[folder] = _directory(stack, folder, target)
    for path, digest in _checksums(manifest).items():
        content, _ = _read(*_slot(folders, path), LIMITS[path])
        _require(hashlib.sha256(content).hexdigest() == digest)


def _source(stack, root, partial):
    folders = {"": root}
    entries = set(os.listdir(root))
    expected = {MANIFEST, "bridge.json", *DIRS}
    _require(entries <= expected if partial else entries == expected)
    for folder in DIRS:
        if folder in entries:
            fd = folders[folder] = _directory(stack, folder, root)
            actual = set(os.listdir(fd))
            names = {p.split("/")[1] for p in LIMITS if p.startswith(folder + "/")}
            _require(actual <= names if partial else actual == names)
    return folders


def migrate(data=Path("/data"), config=Path("/config")):
    """Return True only for a newly completed import."""
    with ExitStack() as stack:
        target = _directory(stack, data, private=False)
        options = json.loads(_read(target, "options.json", 256 * 1024, private=False)[0])
        if options.get("migrate_once") is not True:
            return False
        existing = set(os.listdir(target))
        resume = PENDING in existing
        if resume:
            manifest, guard = _read(target, PENDING, 4096)
            _verify_destination(stack, target, manifest)
        elif existing.intersection((*DIRS, "bridge.json", "bridge.tmp")):
            return False
        try:
            parent = _directory(stack, config, private=False)
            root = _directory(stack, ROOT, parent)
        except FileNotFoundError:
            if resume:
                _remove(target, PENDING, guard)
                os.fsync(target)
            return False
        folders = _source(stack, root, resume)
        info = None
        if not resume or MANIFEST in os.listdir(root):
            staged, info = _read(root, MANIFEST, 4096)
            _require(not resume or staged == manifest)
            manifest = staged
        checksums = _checksums(manifest)
        entries = {}
        files = {}
        for path, limit in LIMITS.items():
            folder, _, name = path.rpartition("/")
            if resume and (folder not in folders or name not in os.listdir(folders[folder])):
                continue
            content, entries[path] = _read(*_slot(folders, path), limit)
            _require(hashlib.sha256(content).hexdigest() == checksums[path])
            files[path] = content
        if not resume:
            _validate(files, options)
            _install(stack, target, files, manifest)
            guard = os.stat(PENDING, dir_fd=target, follow_symlinks=False)

        # Delete only the verified input after /data is durable. A cleanup
        # error must not roll back /data once any source file has been removed.
        for path, original in entries.items():
            _remove(*_slot(folders, path), original)
        if info is not None:
            _remove(root, MANIFEST, info)
        for folder in DIRS:
            if folder in folders:
                _remove(root, folder, os.fstat(folders[folder]))
        _remove(parent, ROOT, os.fstat(root))
        os.fsync(parent)
        _remove(target, PENDING, guard)
        os.fsync(target)
        return True


def main():
    try:
        if migrate():
            print("Bridge-Daten wurden einmalig übernommen.")
    except Exception:
        # Never log paths from a manifest, parser exceptions or key material.
        print("Datenübernahme abgebrochen. Sicherung, Optionen und Dateirechte prüfen.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
