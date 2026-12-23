"""Small, real candle trees for tests that exercise the live receipt protocol."""

import hashlib
from pathlib import Path
from typing import Any


def candle_commitments(root: Path) -> dict[str, Any]:
    def write(directory: str, suffix: str) -> tuple[str, str]:
        name = f"candles/BTCUSDT_{suffix}.csv"
        path = root / directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        content = b"open_time,open,close\n2026-12-09T23:00:00Z,100,101\n"
        path.write_bytes(content)
        return name, hashlib.sha256(content).hexdigest()

    mark_name, mark_hash = write("warmup", "mark")
    market_name, market_hash = write("execution", "market")
    write("warmup-market", "market")
    (root / "execution" / "symbol_map.csv").write_text("coin_id,bitget_symbol\nbitcoin,BTCUSDT\n")
    mark = {mark_name: mark_hash}
    market = {f"{tree}/{market_name}": market_hash for tree in ("execution", "warmup")}

    def digest(files: dict[str, str]) -> str:
        data = b"\n".join(k.encode() + b"\0" + v.encode() for k, v in sorted(files.items()))
        return "sha256:" + hashlib.sha256(data).hexdigest()

    return {
        "raw_dir": str(root / "execution"),
        "warmup_raw_dir": str(root / "warmup"),
        "market_raw_dir": str(root / "execution"),
        "warmup_market_raw_dir": str(root / "warmup-market"),
        "warmup_mark_files": mark,
        "warmup_mark_file_count": 1,
        "warmup_data_fingerprint": digest(mark),
        "market_fill_files": market,
        "market_fill_fingerprint": digest(market),
        "fill_price_source": "bitget_market_1h_open",
    }
