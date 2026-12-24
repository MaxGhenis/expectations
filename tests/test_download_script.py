"""data/raw/download.sh must never lose a file it already has.

The script runs in a scratch copy of the data folders with a fake ``curl``
first on PATH, so nothing here touches the network or the committed data.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "data" / "raw" / "download.sh"
OLD = "earlier copy\n"

# Logs the URL of each call, then writes that URL to the -o file. The URLs in
# FAKE_CURL_BROKEN (one per line) go wrong in the way FAKE_CURL_MODE names.
FAKE_CURL = r"""#!/bin/bash
url="" out=""
while [ $# -gt 0 ]; do
  case "$1" in
    -o) out="$2"; shift ;;
    -A) shift ;;
    https://*) url="$1" ;;
  esac
  shift
done
echo "$url" >> "$FAKE_CURL_LOG"
if printf '%s\n' "$FAKE_CURL_BROKEN" | grep -qxF -- "$url"; then
  case "$FAKE_CURL_MODE" in
    refused) exit 22 ;;
    partial) printf 'half a fi' > "$out"; exit 18 ;;
    interrupted) printf 'half a fi' > "$out"; kill -TERM "$PPID"; exit 18 ;;
  esac
fi
echo "$url" > "$out"
"""


class Sandbox:
    """A scratch data/ folder holding download.sh and the fake curl."""

    def __init__(self, root):
        self.data = root / "data"
        self.raw = self.data / "raw"
        self.raw.mkdir(parents=True)
        (self.data / "docs").mkdir()
        shutil.copy(SCRIPT, self.raw / "download.sh")
        self.bin = root / "bin"
        self.bin.mkdir()
        curl = self.bin / "curl"
        curl.write_text(FAKE_CURL)
        curl.chmod(0o755)
        self.log = root / "curl.log"

    def run(self, broken=(), mode="refused"):
        env = os.environ | {
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "FAKE_CURL_LOG": str(self.log),
            "FAKE_CURL_BROKEN": "\n".join(broken),
            "FAKE_CURL_MODE": mode,
        }
        return subprocess.run(
            ["bash", "download.sh"],
            cwd=self.raw,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def requested(self):
        return self.log.read_text().splitlines()

    def files(self):
        """Every file under data/ but the script, so strays show up too."""
        return {
            str(path.relative_to(self.data)): path.read_text()
            for path in self.data.rglob("*")
            if path.is_file() and path.name != "download.sh"
        }


@pytest.fixture(scope="module")
def targets(tmp_path_factory):
    """{url: file} in download order, as a run with no failures leaves them."""
    sandbox = Sandbox(tmp_path_factory.mktemp("clean"))
    sandbox.run()
    by_url = {text.strip(): name for name, text in sandbox.files().items()}
    return {url: by_url[url] for url in sandbox.requested()}


@pytest.fixture
def sandbox(tmp_path, targets):
    """A sandbox that already has an earlier copy of every file."""
    sandbox = Sandbox(tmp_path)
    for name in targets.values():
        (sandbox.data / name).write_text(OLD)
    return sandbox


def first_ending(targets, suffix):
    return next(url for url, name in targets.items() if name.endswith(suffix))


def after(targets, broken=()):
    """What data/ should hold once every URL but the broken ones arrived."""
    return {name: OLD if url in broken else f"{url}\n" for url, name in targets.items()}


def assert_failure_reported(result, targets, broken):
    assert result.returncode == 1
    failed = [line for line in result.stdout.splitlines() if line.startswith("FAIL ")]
    assert len(failed) == len(broken)
    for line, url in zip(failed, broken, strict=True):
        assert Path(targets[url]).name in line
        assert line.endswith(url)
    summary = result.stdout.splitlines()[-1]
    assert summary.startswith(f"{len(broken)} ")
    assert "kept" in summary


def test_every_download_succeeds(sandbox, targets):
    result = sandbox.run()

    assert result.returncode == 0
    assert len(targets) > 1
    assert sandbox.files() == after(targets)
    for name in targets.values():
        assert (sandbox.data / name).stat().st_mode & 0o777 == 0o644


@pytest.mark.parametrize("mode", ["refused", "partial"])
@pytest.mark.parametrize("suffix", [".xlsx", ".pdf"])
def test_one_failure_keeps_the_earlier_copy(sandbox, targets, suffix, mode):
    broken = [first_ending(targets, suffix)]

    result = sandbox.run(broken, mode)

    assert_failure_reported(result, targets, broken)
    assert sandbox.requested() == list(targets)
    assert sandbox.files() == after(targets, broken)


def test_failure_of_the_last_download_is_reported(sandbox, targets):
    broken = [list(targets)[-1]]

    result = sandbox.run(broken)

    assert_failure_reported(result, targets, broken)
    assert sandbox.files() == after(targets, broken)


def test_every_download_fails(sandbox, targets):
    broken = list(targets)

    result = sandbox.run(broken, "partial")

    assert_failure_reported(result, targets, broken)
    assert sandbox.requested() == broken
    assert sandbox.files() == after(targets, broken)


@pytest.mark.parametrize("mode", ["refused", "partial"])
def test_failure_of_a_new_file_leaves_nothing_behind(sandbox, targets, mode):
    broken = [first_ending(targets, ".xlsx")]
    name = targets[broken[0]]
    (sandbox.data / name).unlink()

    result = sandbox.run(broken, mode)

    assert_failure_reported(result, targets, broken)
    expected = after(targets, broken)
    del expected[name]
    assert sandbox.files() == expected


def test_interruption_keeps_the_earlier_copies(sandbox, targets):
    urls = list(targets)
    stop = len(urls) // 2

    result = sandbox.run([urls[stop]], "interrupted")

    assert result.returncode != 0
    assert sandbox.requested() == urls[: stop + 1]
    assert sandbox.files() == after(targets, urls[stop:])
