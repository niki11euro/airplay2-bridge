"""Check the staged tree locally before publishing. Does not use the network."""
import ast
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
APP = "airplay2_bridge/"
RULES = {
    "network address": r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])|\b[\da-f]{2}(?:[:-][\da-f]{2}){5}\b|\b[\da-f]{1,4}(?::[\da-f]{1,4}){7}\b",
    "local path": r"/(?:Users|home|Volumes)/[^/\s]+/|[A-Z]:\\Users\\",
    "private key": r"-----BEGIN [^-]*PRIVATE KEY-----",
    "contact": r"[\w.+-]+@[a-z\d-]+(?:\.[a-z\d-]+)+\b",
    "access token": r"(?:gh[pousr]_|github_pat_)[a-z\d_]{25,}|eyJ[\w-]{10,}\.[\w-]+\.[\w-]+",
    "device identifier": r"\b[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}\b",
    "local host": r"\b[a-z\d-]+\.(?:lan|home\.arpa|fritz\.box|duckdns\.org)\b",
}
PATH = re.compile(
    r"(?:README\.md|repository\.yaml|\.gitignore|check_release\.py|airplay2_bridge/(?:"
    r"config\.yaml|requirements\.txt|Dockerfile|\.dockerignore|(?:README|DOCS|THIRD_PARTY|CHANGELOG)\.md|"
    r"(?:experimental/)?[a-z_]+\.py|inputs/(?:build\.sh|fetch\.py|SHA256SUMS)|"
    r"ui/(?:[a-z-]+\.(?:js|css)|index\.html)|tests/(?:test_[a-z0-9_]+\.(?:js|py)|"
    r"ssba_writer\.c|browser/[a-z_]+\.(?:js|py))))"
)


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT)


def main():
    failed = []
    files = {}
    for entry in git("ls-files", "-s", "-z").decode().split("\0"):
        if not entry:
            continue
        meta, name = entry.split("\t", 1)
        if not PATH.fullmatch(name) or not meta.startswith(("100644 ", "100755 ")) or not meta.endswith(" 0"):
            failed.append("Unexpected file or mode in index")
            continue
        raw = git("show", ":" + name)
        if len(raw) > 512 * 1024 or b"\0" in raw:
            failed.append(f"{name} binary or oversized file")
            continue
        body = files[name] = raw.decode("utf-8")
        for rule, pattern in RULES.items():
            for match in re.finditer(pattern, body, re.I):
                line = body.count("\n", 0, match.start()) + 1
                failed.append(f"{name} line {line} possible {rule}")
        if name.endswith(".py"):
            ast.parse(body, filename=name)
    config = files.get(APP+"config.yaml", "")
    version = re.search(r'^version: "(\d+\.\d+\.\d+)"$', config, re.M)
    refs = re.findall(r'\?v=([^"]+)', files.get(APP+"ui/index.html", ""))
    if (not version or len(refs) != 5 or set(refs) != {version[1]}
            or f'VERSION = "{version[1]}"' not in files.get(APP+"panel.py", "")
            or f"## {version[1]}\n" not in files.get(APP+"CHANGELOG.md", "")):
        failed.append("Inconsistent release version")
    if (config.count('    entity: ""') != 2 or config.count('    provider: ""') != 2
            or config.count("    latency_ms: 0") != 2 or '  sendspin_entity: ""' not in config
            or '  migrate_once: false' not in config or '  forget_echo: false' not in config
            or '  echo_enabled: true' not in config or "repository.yaml" not in files):
        failed.append("Check app defaults or repository descriptor")
    for line in files[APP+"Dockerfile"].splitlines():
        if line.startswith("COPY ") and "--from=" not in line:
            for path in line.split()[1:-1]:
                if APP + path not in files:
                    failed.append("Missing build input")
    if failed:
        print("\n".join(failed), file=sys.stderr)
        return 1
    print(f"Checked {len(files)} staged files. Review the diff and commit identity before pushing.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
