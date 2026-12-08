"""Restore the frozen data fixture for the canonical-data checks."""

import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_COMMIT = "6eef8d08cfe324484e43c6112f6e6c303d028a8a"


def main():
    baseline = ROOT / ".quality-baseline/data"
    current = ROOT / ".quality-data/data"
    if baseline.exists() or current.exists():
        raise SystemExit("Use a fresh checkout, or move the existing .quality-baseline and .quality-data aside.")
    with TemporaryDirectory() as work:
        archive = Path(work) / "data.zip"
        subprocess.run(["git", "archive", "--format=zip", "-o", str(archive), FIXTURE_COMMIT, "data"],
                       cwd=ROOT, check=True)
        with ZipFile(archive) as snapshot:
            snapshot.extractall(baseline.parent)
    shutil.copytree(baseline, current)
    shutil.copytree(ROOT / "data", current, dirs_exist_ok=True)


if __name__ == "__main__":
    main()
