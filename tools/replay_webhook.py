"""Send signed WHOOP-style webhook deliveries to a URL, to exercise a deployment.

Signs exactly as WHOOP does (see ``whoop_exporter/webhook.py``) with your app's
client secret, so it works against a local ``functions-framework`` process or a
deployed function. Use ``--repeat`` to send the same delivery several times (all
but the first should be acknowledged as duplicates) and ``--age`` to send a
correctly signed but old request (it must be rejected with 401).

    export WHOOP_CLIENT_SECRET=...   # never put the secret on the command line
    functions-framework --target whoop_webhook --port 8080 &
    python -m tools.replay_webhook --url http://localhost:8080 \\
        --type sleep.updated --id 5a3b1e00-0000-4000-8000-000000000001 --repeat 3

Only send ids you own: a real delivery makes the function fetch that record
from the WHOOP API with your account's token.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Sequence

from whoop_exporter.webhook import SIGNATURE_HEADER, TIMESTAMP_HEADER, compute_signature

SECRET_ENV = "WHOOP_CLIENT_SECRET"  # noqa: S105 (variable *name*)


def build_delivery(
    secret: str,
    *,
    event_type: str,
    record_id: str,
    user_id: str,
    trace_id: str,
    now: float,
) -> tuple[bytes, dict[str, str]]:
    """Return the raw body and the headers WHOOP would send."""
    body = json.dumps(
        {"user_id": user_id, "id": record_id, "type": event_type, "trace_id": trace_id},
        separators=(",", ":"),
    ).encode("utf-8")
    timestamp = str(int(now * 1000))
    return body, {
        "Content-Type": "application/json",
        TIMESTAMP_HEADER: timestamp,
        SIGNATURE_HEADER: compute_signature(secret, timestamp, body),
    }


def send(url: str, body: bytes, headers: dict[str, str], timeout: float = 30) -> tuple[int, str]:
    if not url.startswith(("http://", "https://")):
        raise ValueError("url must start with http:// or https://")
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")  # noqa: S310
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:  # noqa: S310
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def main(argv: Sequence[str] | None = None, *, env: dict[str, str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--url", required=True)
    parser.add_argument("--type", default="sleep.updated", dest="event_type")
    parser.add_argument("--id", required=True, dest="record_id")
    parser.add_argument("--user-id", default="10000001")
    parser.add_argument("--trace-id", default=None, help="default: a fresh UUID per run")
    parser.add_argument("--repeat", type=int, default=1, help="send the same delivery N times")
    parser.add_argument("--age", type=float, default=0, help="sign as if this many seconds ago")
    args = parser.parse_args(argv)

    secret = (os.environ if env is None else env).get(SECRET_ENV, "")
    if not secret:
        print(f"error: set {SECRET_ENV} in the environment", file=sys.stderr)
        return 2
    if args.repeat < 1:
        print("error: --repeat must be at least 1", file=sys.stderr)
        return 2

    body, headers = build_delivery(
        secret,
        event_type=args.event_type,
        record_id=args.record_id,
        user_id=args.user_id,
        trace_id=args.trace_id or str(uuid.uuid4()),
        now=time.time() - args.age,
    )
    worst = 0
    for attempt in range(1, args.repeat + 1):
        status, text = send(args.url, body, headers)
        print(f"#{attempt}: HTTP {status} {text.strip()}")
        worst = max(worst, status)
    return 0 if worst < 400 else 1


if __name__ == "__main__":
    raise SystemExit(main())
