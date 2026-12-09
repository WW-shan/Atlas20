"""Send a concise Telegram alert when a live preparation/wrapper stage fails."""

# ruff: noqa: E402

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_ROOT / "src"
for path in (PROJECT_ROOT, SRC_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from scripts.send_telegram_signal import _chat_ids, send_telegram_message  # noqa: E402


def _short_profile_label(profile: str) -> str:
    cleaned = str(profile or "").strip()
    if cleaned == "ls104-g175-m090":
        return "LS104-G175-M090"
    if cleaned == "ls45-g125":
        return "LS45-G125"
    return cleaned or "unknown"


def format_stage_failure_message(
    *,
    stage: str,
    profile: str,
    exit_code: int,
    now: datetime,
    log_hint: str = "",
) -> str:
    moment = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
    beijing = moment.astimezone(timezone(timedelta(hours=8)))
    lines = [
        f"🚨 Atlas20 {stage}失败",
        f"时间：{beijing.strftime('%Y-%m-%d %H:%M')} 北京",
        f"策略：{_short_profile_label(profile)}",
        f"退出码：{int(exit_code)}",
        "状态：09:05 自动执行将因缺少当日准备回执而拒单，请及时排查",
    ]
    if log_hint:
        lines.append(f"日志：{log_hint}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", default="08:05 盘前准备")
    parser.add_argument("--profile", default=os.environ.get("ATLAS20_TRACK_PROFILE", ""))
    parser.add_argument("--exit-code", type=int, default=1)
    parser.add_argument("--log-hint", default="")
    args = parser.parse_args(argv)

    message = format_stage_failure_message(
        stage=str(args.stage),
        profile=str(args.profile),
        exit_code=int(args.exit_code),
        now=datetime.now(timezone.utc),
        log_hint=str(args.log_hint),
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
