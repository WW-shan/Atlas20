"""Send a concise Telegram alert when a live preparation/wrapper stage fails."""

# ruff: noqa: E402

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
import urllib.error
import urllib.request

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_ROOT / "src"
for path in (PROJECT_ROOT, SRC_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))


def _fallback_chat_ids(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [part.strip() for part in str(raw).split(",") if part.strip()]


def _fallback_send_telegram_message(
    message: str,
    *,
    token: str,
    chat_id: str,
    api_base: str = "https://api.telegram.org",
) -> None:
    """Stdlib fallback so wrapper failure alerts still work if .venv is broken."""
    url = f"{api_base.rstrip('/')}/bot{token}/sendMessage"
    body = json.dumps(
        {
            "chat_id": chat_id,
            "text": message[:4000],
            "disable_web_page_preview": True,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Telegram HTTP {exc.code}") from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Telegram network error: {exc.reason}") from None
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        raise RuntimeError("Telegram response did not confirm delivery")


try:
    from scripts.send_telegram_signal import _chat_ids, send_telegram_message  # noqa: E402
except ModuleNotFoundError:
    _chat_ids = _fallback_chat_ids
    send_telegram_message = _fallback_send_telegram_message  # type: ignore[assignment]


def _short_profile_label(profile: str) -> str:
    cleaned = str(profile or "").strip()
    if cleaned == "l106-purelong-g125-m090":
        return "L106-PURELONG-G125-M090"
    if cleaned == "ls104-g175-m090":
        return "LS104-G175-M090"
    if cleaned == "ls45-g125":
        return "LS45-G125"
    return cleaned or "unknown"


def _default_status_hint(stage: str) -> str:
    if "准备" in stage:
        return "09:05 自动执行将因缺少当日准备回执而拒单，请及时排查"
    if "巡检" in stage:
        return "只读巡检包装层异常退出（未下单），请检查虚拟环境、时区或日志"
    return "定时任务未正常完成，请核对实盘状态与日志后再决定是否人工恢复"


def format_stage_failure_message(
    *,
    stage: str,
    profile: str,
    exit_code: int,
    now: datetime,
    log_hint: str = "",
    status_hint: str = "",
) -> str:
    moment = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
    beijing = moment.astimezone(timezone(timedelta(hours=8)))
    resolved_status = status_hint or _default_status_hint(stage)
    lines = [
        f"🚨 Atlas20 {stage}失败",
        f"时间：{beijing.strftime('%Y-%m-%d %H:%M')} 北京",
        f"策略：{_short_profile_label(profile)}",
        f"退出码：{int(exit_code)}",
        f"状态：{resolved_status}",
    ]
    if log_hint:
        lines.append(f"日志：{log_hint}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", default="08:18 盘前准备")
    parser.add_argument("--profile", default=os.environ.get("ATLAS20_TRACK_PROFILE", ""))
    parser.add_argument("--exit-code", type=int, default=1)
    parser.add_argument("--log-hint", default="")
    parser.add_argument("--status-hint", default="")
    args = parser.parse_args(argv)

    message = format_stage_failure_message(
        stage=str(args.stage),
        profile=str(args.profile),
        exit_code=int(args.exit_code),
        now=datetime.now(timezone.utc),
        log_hint=str(args.log_hint),
        status_hint=str(args.status_hint),
    )
    print(message)
    token = os.environ.get("ATLAS20_TELEGRAM_BOT_TOKEN", "")
    chat_ids = _chat_ids(os.environ.get("ATLAS20_TELEGRAM_CHAT_ID"))
    if not token or not chat_ids:
        print("no Telegram credentials available for stage failure alert", file=sys.stderr)
        return 1
    api_base = os.environ.get("ATLAS20_TELEGRAM_API_BASE", "https://api.telegram.org")
    failed = False
    for chat_id in chat_ids:
        try:
            send_telegram_message(
                message,
                token=token,
                chat_id=chat_id,
                api_base=api_base,
            )
        except Exception as exc:  # noqa: BLE001
            failed = True
            print(f"could not send stage failure Telegram alert: {exc}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
