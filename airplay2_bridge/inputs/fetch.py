"""Fetch the pinned native build inputs. Usage: python fetch.py DESTINATION."""

import hashlib
from pathlib import Path
import sys
import time
from urllib.request import urlopen


SOURCES = {
    "nqptp-1.2.9.tar.gz": "https://codeload.github.com/mikebrady/nqptp/tar.gz/ab8fb67483411640fd7f1e193889482f2421c37c",
    "shairport-sync-5.9.tar.gz": "https://codeload.github.com/mikebrady/shairport-sync/tar.gz/43e54632377e80e9486aa09a9cadcc057bf50c3e",
    "receiver-0.11.0.tar.gz": "https://codeload.github.com/JaKobe924/better-airplay-receiver/tar.gz/2bf6e049ff039223f74e764292c131a03c71c11c",
}
LIMIT = 8 * 1024 * 1024


def fetch(url: str) -> bytes:
    for attempt in range(3):
        try:
            with urlopen(url, timeout=30) as response:
                return response.read(LIMIT + 1)
        except OSError:
            if attempt == 2:
                raise
            time.sleep(2**attempt)


def main(dest: Path) -> None:
    lines = Path(__file__).with_name("SHA256SUMS").read_text().splitlines()
    hashes = {name: digest for digest, name in (line.split() for line in lines)}
    if hashes.keys() != SOURCES.keys() or len(lines) != len(SOURCES):
        raise SystemExit("Source list and checksums disagree")
    dest.mkdir(parents=True, exist_ok=True)
    for name, url in SOURCES.items():
        print(f"Downloading {name}", flush=True)
        data = fetch(url)
        if len(data) > LIMIT or hashlib.sha256(data).hexdigest() != hashes[name]:
            raise SystemExit(f"Source verification failed for {name}")
        (dest / name).write_bytes(data)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    main(Path(sys.argv[1]))
