"""Save AWS guides as markdown, for docs_corpus.py, through the public AWS Knowledge MCP server.

    python benchmarks/fetch_aws_docs.py OUT codedeploy/latest/userguide lambda/latest/dg

Every guide publishes the list of its pages as llms.txt, next to them. This asks for one batch
of five pages at a time and stops if the server keeps refusing. Pages already saved are skipped.
"""

from __future__ import annotations

import json
import re
import sys
import time
import urllib.request
from pathlib import Path

SERVER, DOCS = "https://knowledge-mcp.global.api.aws", "https://docs.aws.amazon.com/"


def read(urls: list[str]) -> list[dict]:
    ask = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "aws___read_documentation", "arguments": {"requests": [{"url": u, "max_length": 999999} for u in urls]}}}
    request = urllib.request.Request(SERVER, json.dumps(ask).encode(), {
        "content-type": "application/json", "accept": "application/json, text/event-stream"})
    for wait in (5, 30, None):
        try:
            with urllib.request.urlopen(request, timeout=120) as r:
                body = r.read().decode("utf-8")
            if not body.lstrip().startswith("{"):  # an event stream
                body = [x[5:] for x in body.splitlines() if x.startswith("data:")][-1]
            answer = json.loads("".join(c.get("text", "") for c in json.loads(body)["result"]["content"]))
            return answer["content"]["result"]
        except (OSError, ValueError, KeyError, IndexError) as e:
            if wait is None:
                sys.exit(f"The server keeps refusing, so this stops here: {e!r}")
            time.sleep(wait)
    raise AssertionError


def main() -> None:
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    out = Path(sys.argv[1]).resolve()
    for guide in sys.argv[2:]:
        index = read([f"{DOCS}{guide}/llms.txt"])[0]
        listed = re.findall(rf"\(({re.escape(DOCS)}[^)#\s]+\.md)\)", index.get("content") or "")
        want = {u: out / u.removeprefix(DOCS) for u in sorted(set(listed)) if not u.endswith("/full.md")}
        if any(not p.resolve().is_relative_to(out) for p in want.values()):
            sys.exit(f"{guide} lists a page outside {out}")
        todo = [u for u, p in want.items() if not p.exists()]
        print(f"{guide}: {len(want)} pages, {len(todo)} to fetch", flush=True)
        for i in range(0, len(todo), 5):
            for page in read(todo[i:i + 5]):
                if page.get("status") != "SUCCESS" or page.get("truncated") or page.get("url") not in want:
                    print(f"  skipped {page.get('url')}")
                    continue
                text = page["content"]
                if text.startswith("Table of Contents:\n"):  # the server adds this
                    text = text.partition("\n\n")[2]
                want[page["url"]].parent.mkdir(parents=True, exist_ok=True)
                want[page["url"]].write_text(text, "utf-8")


if __name__ == "__main__":
    main()
