"""Record the curated government context pages (govtools/sources.json) as fixtures.

    python scripts/record_context.py              # every source
    python scripts/record_context.py --id epa-cwsrf-about

Each page is fetched through govtools (the same curated list, https .gov check, refused redirects,
timeout and size cap the app uses) and checked with get_context before it is saved. The raw bytes
are written unchanged to tests/fixtures/usaspending/ctx_<id>.response.html, and the URL and
retrieval time to index.json ("method": "GET"), so tests and GOVTOOLS_REPLAY demos use the recording.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from govtools.context import get_context, load_sources  # noqa: E402
from govtools.http import Fetcher, RecordedTransport  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures" / "usaspending"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--id", default="", help="one source id; empty means every source")
    a = ap.parse_args()
    sources = load_sources()
    chosen = [sources[a.id]] if a.id else list(sources.values())
    fetcher = Fetcher(pages={s.url for s in chosen})
    index_path = FIXTURES / "index.json"
    index = json.loads(index_path.read_text(encoding="utf-8"))
    for src in chosen:
        raw, retrieved = fetcher.get(src.url)
        stem = f"ctx_{src.id}"
        (FIXTURES / f"{stem}.response.html").write_bytes(raw)
        index["recordings"] = [r for r in index["recordings"] if r["stem"] != stem]
        index["recordings"].append({"stem": stem, "endpoint": src.url, "method": "GET", "retrieved_at_utc": retrieved})
        index_path.write_text(json.dumps(index, indent=2) + "\n", encoding="utf-8", newline="")
        replay = Fetcher(RecordedTransport(FIXTURES), pages={src.url})
        for listing in src.programs:  # the recording must pass the same checks the app applies
            page = get_context(src, replay, listing)
            print(f"{stem}: {len(raw):,} bytes, retrieved {retrieved}, {listing}: {len(page.excerpts)} excerpts")


if __name__ == "__main__":
    main()
