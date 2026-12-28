"""Version pinning and read-only access. No network or automatic publication."""
import hashlib
import json
import os
import re
import sqlite3
import unicodedata
from contextlib import closing, contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent
HOME = Path(os.environ.get("ASSETHUB_TAXONOMY_DIR", ROOT.parents[2] / ".taxonomy")).resolve()
CATEGORY = "gid://shopify/TaxonomyCategory/"
RELEASE = "2026-08"
RULE_VERSION = "ingestion-5.0"
MAPPING = json.loads((ROOT / "mapping.json").read_text(encoding="utf8"))
WARDROBE = json.loads((ROOT.parent / "media/wardrobe.json").read_text(encoding="utf8"))


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


VERSION = "zh-CN-{}-{}-{}".format(RELEASE, MAPPING["version"],
                                 digest([WARDROBE, MAPPING, RULE_VERSION, "schema-1"])[:24])
LOCAL = "local-" + VERSION


def key(text):
    return "".join(unicodedata.normalize("NFKC", text).casefold().split())


def dictionary_version():
    pointer = HOME / "active"
    try:
        version = pointer.read_text(encoding="utf8").strip()
    except FileNotFoundError:
        return LOCAL
    if version != VERSION or not (HOME / version / "index.sqlite").is_file():
        raise ValueError("taxonomy snapshot missing or incompatible")
    return version


@contextmanager
def reader(version):
    if version == LOCAL:
        yield None
        return
    if version != VERSION or not re.fullmatch(r"[a-zA-Z0-9-]+", version):
        raise ValueError("taxonomy version mismatch")
    path = HOME / version / "index.sqlite"
    if not path.is_file():
        raise ValueError("taxonomy snapshot unavailable")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        if db.execute("SELECT version FROM metadata").fetchone()[0] != version:
            raise ValueError("taxonomy snapshot mismatch")
        yield db
