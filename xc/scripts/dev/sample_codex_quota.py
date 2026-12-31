"""Run once per minute under the authorized platform Codex profile."""
import asyncio
import json
import os
import signal
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile


async def read_limits():
    process = await asyncio.create_subprocess_exec(
        "codex", "app-server", start_new_session=True, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(15):
            for index, (method, params) in enumerate((
                ("initialize", {"clientInfo": {"name": "xcagi_quota", "version": "1"}}),
                ("account/rateLimits/read", {}),
            )):
                request = {"id": index, "method": method, "params": params}
                process.stdin.write(json.dumps(request).encode() + b"\n")
                await process.stdin.drain()
                while line := await process.stdout.readline():
                    reply = json.loads(line)
                    if reply.get("id") == index:
                        if "result" not in reply:
                            raise RuntimeError(f"Codex {method} failed")
                        break
                else:
                    raise RuntimeError("Codex disconnected")
            return reply["result"]
    finally:
        if process.returncode is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        await process.wait()


if __name__ == "__main__":
    path = Path(os.environ["XCAGI_CODEX_QUOTA_FILE"])
    owner = os.getenv("XCAGI_PLATFORM_CODEX_ACCOUNT_ID") or path.with_name("account").read_text().strip()
    result = asyncio.run(read_limits())
    if not owner or result.get("accountId") != owner:
        if path.name == "snapshot.json" and path.parent.name == "CodexQuota":
            path.unlink(missing_ok=True)
        raise SystemExit("Codex account binding mismatch")
    buckets = result.get("rateLimitsByLimitId")
    row = buckets.get("codex") if isinstance(buckets, dict) else result.get("rateLimits") if buckets is None else None
    with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as out:
        json.dump({"checked_at": datetime.now(UTC).isoformat(), "accountId": owner,
                   "rateLimits": {key: row.get(key) for key in ("limitId", "primary", "secondary")}
                   if isinstance(row, dict) else None}, out)
    Path(out.name).replace(path)
