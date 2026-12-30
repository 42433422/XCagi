"""UsageSummary control-plane operations with explicit callback dependencies."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse

from app.application.admin_control.protocols import ErrorPolicy, JsonObject


class UsageSummary:
    def __init__(
        self,
        *,
        errors: ErrorPolicy,
        to_int: Callable[[object], int],
        collect_codex_usage: Callable[[], JsonObject],
        collect_cursor_usage: Callable[[], JsonObject],
        collect_local_ledger: Callable[[], JsonObject],
        collect_mimo_usage: Callable[[], JsonObject],
        collect_trae_usage: Callable[[], JsonObject],
        estimate_cost: Callable[[str, JsonObject], float],
        build_token_usage_summary: Callable[[], JsonObject],
        collect_platform_quota: Callable[[Request], Awaitable[JsonObject]] | None = None,
    ) -> None:
        self._errors = errors
        self._to_int = to_int
        self._collect_codex_usage = collect_codex_usage
        self._collect_cursor_usage = collect_cursor_usage
        self._collect_local_ledger = collect_local_ledger
        self._collect_mimo_usage = collect_mimo_usage
        self._collect_trae_usage = collect_trae_usage
        self._estimate_cost = estimate_cost
        self._call_build_token_usage_summary = build_token_usage_summary
        self._collect_platform_quota = collect_platform_quota

    def _estimate_cost_usd(self, source_key: str, data: dict[str, Any]) -> float:
        """估算费用（美元）。Cursor 用精确 cents，其余按 API 单价估算。"""
        if not data.get("available"):
            return 0.0
        if source_key == "cursor":
            return self._to_int(data.get("cost_cents")) / 100.0
        if source_key == "codex":
            prompt = self._to_int(data.get("prompt_tokens"))
            cached = self._to_int(data.get("cache_read_tokens"))
            output = self._to_int(data.get("completion_tokens"))
            reasoning = self._to_int(data.get("reasoning_tokens"))
            uncached = max(0, prompt - cached)
            return (
                uncached * 5 / 1000000
                + cached * 1.25 / 1000000
                + (output + reasoning) * 10 / 1000000
            )
        if source_key == "trae":
            prompt = self._to_int(data.get("prompt_tokens"))
            output = self._to_int(data.get("completion_tokens"))
            return (prompt + output) * 5 / 7.2 / 1000000
        if source_key == "local":
            return self._to_int(data.get("cost_units")) / 100.0
        if source_key == "mimo":
            return 0.0
        return 0.0

    def _build_token_usage_summary(self) -> dict[str, Any]:
        """聚合 5 个来源的 token 用量（平台制作 Token）。"""
        local = self._collect_local_ledger()
        cursor = self._collect_cursor_usage()
        codex = self._collect_codex_usage()
        trae = self._collect_trae_usage()
        mimo = self._collect_mimo_usage()
        sources = {"local": local, "cursor": cursor, "codex": codex, "trae": trae, "mimo": mimo}
        for key, src in sources.items():
            src["estimated_cost_usd"] = round(self._estimate_cost(key, src), 2)
        grand_total = sum(self._to_int(s.get("total_tokens")) for s in sources.values())
        grand_prompt = sum(self._to_int(s.get("prompt_tokens")) for s in sources.values())
        grand_completion = sum(self._to_int(s.get("completion_tokens")) for s in sources.values())
        grand_cost = round(sum(s.get("estimated_cost_usd", 0.0) for s in sources.values()), 2)
        summary = {
            "success": True,
            "grand_total_tokens": grand_total,
            "grand_prompt_tokens": grand_prompt,
            "grand_completion_tokens": grand_completion,
            "grand_cost_usd": grand_cost,
            "sources": sources,
            "collected_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        try:
            from app.infrastructure.billing.platform_made_tokens import write_public_snapshot

            snapshot_path = write_public_snapshot(summary)
            summary["public_snapshot_path"] = str(snapshot_path)
        except self._errors.recoverable() as exc:
            self._errors.logger.warning("platform_made_tokens snapshot write failed: %s", exc)
        return summary

    async def admin_token_usage(self, request: Request):
        """平台制作 Token：本地账本 + Cursor + Codex + Trae + mimo。"""
        from app.fastapi_routes.xcmax_admin_auth import require_platform_model_admin_session

        if (denied := require_platform_model_admin_session(request)) is not None:
            return denied
        return JSONResponse(
            await asyncio.to_thread(self._call_build_token_usage_summary),
            headers={"Cache-Control": "no-store"},
        )

    async def admin_model_resources(self, request: Request):
        """Read-only platform management projection; no external provider requests."""
        from app.fastapi_routes.xcmax_admin_auth import require_platform_model_admin_session

        if (denied := require_platform_model_admin_session(request)) is not None:
            return denied
        collector = self._collect_platform_quota
        return JSONResponse(
            await self.model_resources_projection(
                (lambda: collector(request)) if collector is not None else None,
            ),
            headers={"Cache-Control": "no-store"},
        )

    async def model_resources_projection(
        self, collect_snapshot: Callable[[], Awaitable[JsonObject]] | None,
    ) -> JsonObject:
        """Same sanitized ledger/window projection for already-authorized management surfaces."""
        try:
            local = await asyncio.to_thread(self._collect_local_ledger)
        except self._errors.recoverable():
            local = {}
        snapshot = {}
        if collect_snapshot is not None:
            try:
                snapshot = await collect_snapshot()
            except self._errors.recoverable():
                pass
        return await asyncio.to_thread(project_model_resources, local, snapshot)


def project_model_resources(local: JsonObject, snapshot: JsonObject | None = None) -> JsonObject:
    """Project an existing ledger, not a second ledger or account quota collector.

    Provider account quotas require an independently authenticated provider snapshot.
    Neither internal cost units nor static/manual MiMo history supply that snapshot.
    This projection is intentionally distinct from any future tenant/BYOK view.
    """
    def count(value):
        return value if type(value) is int and value >= 0 else None

    sampled = datetime.now(UTC).isoformat()
    available = local.get("available") is True and local.get("estimated") is not True
    by_model = local.get("by_model") if available else {}
    by_model = by_model if isinstance(by_model, dict) else {}
    from app.application.quota_window_projection import (
        codex_subscription_windows,
        xiaomi_credit_windows,
    )

    snapshot = snapshot or {}
    providers = []
    for provider, aliases in (("Kimi", {"kimi", "moonshot"}), ("MiMo", {"mimo", "xiaomi", "xiaomi-mimo"}), ("Codex", set())):
        counts = [
            count(item.get("total")) for name, item in by_model.items()
            if isinstance(name, str) and name.partition("/")[0].lower() in aliases and isinstance(item, dict)
        ]
        status, windows = "unknown", []
        if provider == "Codex":
            try:
                path = os.getenv("XCAGI_CODEX_QUOTA_FILE")
                owner = os.getenv("XCAGI_PLATFORM_CODEX_ACCOUNT_ID")
                if sys.platform == "darwin" and path is None and owner is None:
                    root = Path.home() / "Library/Application Support/XCAGI/CodexQuota"
                    owner = (root / "account").read_text(encoding="utf-8").strip()
                    path = root / "snapshot.json"
                data = json.loads(Path(path).read_text(encoding="utf-8")) if owner and path else None
                if isinstance(data, dict):
                    status, windows, _ = codex_subscription_windows(
                        data, expected_account_id=owner,
                        checked_at=data.get("checked_at"),
                    )
            except (OSError, ValueError):
                status = "unknown"
        if provider in {"Kimi","MiMo"} and snapshot.get("ok") is True and snapshot.get("scope") == "platform_ai_employees" and snapshot.get("live_probe") is False:
            from app.application.quota_window_projection import kimi_code_windows
            source, project = ("kimi_code", kimi_code_windows) if provider == "Kimi" else ("xiaomi", xiaomi_credit_windows)
            for row in snapshot.get("providers") or []:
                if isinstance(row, dict) and row.get("provider") == source and row.get("configured") is True:
                    status, windows = project(row, checked_at=snapshot.get("checked_at"))
                    break
        providers.append({
            "provider": provider,
            "sample_tokens": sum(counts) if counts and all(n is not None for n in counts) else None,
            "quota_status": status,
            "quota_windows": windows,
            "estimated_work_seconds": None,
        })
    return {
        "success": True,
        "scope": "platform_admin",
        "sampled_at": sampled,
        "ledger": {
            "source": "local_model_usage_ledger",
            "sample_window": "latest_500_records",
            "records": count(local.get("records")) if available else None,
            "prompt_tokens": count(local.get("prompt_tokens")) if available else None,
            "completion_tokens": count(local.get("completion_tokens")) if available else None,
            "total_tokens": count(local.get("total_tokens")) if available else None,
        },
        "providers": providers,
        "task_budget": {"status": "unknown", "remaining_cost_units": None},
    }
