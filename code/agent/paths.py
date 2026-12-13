"""Where things live. Works both in the repo checkout (code/ beside dataset/) and
from a clean extract of code.zip (pass --dataset or set AGENT_DATASET)."""
import os
from pathlib import Path

CODE = Path(__file__).resolve().parents[1]          # the solution root (code/ in the repo, zip root when extracted)
REPO = CODE.parent


def _find_dataset() -> Path:
    for c in [os.environ.get("AGENT_DATASET"), Path.cwd() / "dataset", REPO / "dataset"]:
        if c and (Path(c) / "marketing_requests.csv").exists():
            return Path(c).resolve()
    return REPO / "dataset"


DATASET = _find_dataset()


def set_dataset(p) -> None:
    global DATASET
    DATASET = Path(p).resolve()


def dataset() -> Path:
    return DATASET


def env_file() -> Path | None:
    for c in [Path.cwd() / ".env", REPO / ".env", CODE / ".env"]:
        if c.exists():
            return c
    return None
