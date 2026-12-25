"""Private Bitget UTA (v3) client for the live derivatives executor.

The research track deliberately runs on public data.  This module is the one
place that talks to a *private* Bitget account, because the daily rebalance
plan has to be sized from the real balance instead of the 1,000 USDT research
reference:

* ``GET  /api/v3/account/assets``          - equity / available margin
* ``GET  /api/v3/position/current-position`` - per-leg size and isolated margin
* ``POST /api/v3/account/set-leverage``    - isolated leverage per symbol
* ``POST /api/v3/account/set-margin``      - add/remove isolated margin
* ``POST /api/v3/trade/place-order``       - market open/reduce orders

Endpoint paths and payload fields were verified against the live API and the
official docs on 2026-10-10: ``/api/v2/mix/position/adjust-position-margin``
does not exist (HTTP 404); isolated-margin adjustment is the UTA v3
``/api/v3/account/set-margin`` endpoint with ``operation=add|remove``.

The client never trades on its own.  ``place_order`` is called by
``scripts/execute_live_plan.py`` (``make execute-plan-live``, systemd timer),
which is a dry run unless ``--live`` is passed, and by the one-off drill
scripts used to validate the venue.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import math
from typing import Any, TypeAlias
from urllib.parse import urlencode

import requests

from atlas20.derivatives.bitget import BITGET_BASE_URL, BitgetAPIError

UTA_CATEGORY = "USDT-FUTURES"
MARK_PRICE_TRIGGER = "mark"
_OrderNumber: TypeAlias = Decimal | str | int | float


def account_fingerprint(account_info: Mapping[str, Any]) -> str:
    """Stable non-secret fingerprint for one Bitget trading account."""

    user_id = str(account_info.get("userId") or account_info.get("accountId") or "").strip()
    if not user_id:
        raise ValueError("Bitget account info has no stable userId/accountId")
    return hashlib.sha256(f"atlas20:bitget-user:{user_id}".encode("utf-8")).hexdigest()[:16]


def account_state_binding_issue(
    state: Mapping[str, Any], current_fingerprint: str
) -> str | None:
    """Reject legacy or cross-account execution state before placing risk."""

    stored = str(state.get("account_fingerprint") or "").strip()
    has_history = bool(state.get("last_key")) or bool(state.get("runs"))
    if stored and stored != current_fingerprint:
        return "execution state belongs to a different Bitget account"
    if has_history and not stored:
        return "execution state is not bound to a Bitget account"
    return None


def isolated_margin_capability_error(account_info: Mapping[str, Any]) -> str | None:
    """Known Bitget account classifications that reject isolated futures.

    Copy-trading / elite-trader APIs can persist an isolated symbol config and
    still reject the order with ``25200 fixedMargin not support``.  The
    ``traderType`` label alone is not decisive: a normal trading account can
    still carry ``traderType=trader`` after its copy-trading role is removed.
    New risk also requires affirmative trading permissions for this API key.
    """

    permissions_raw = account_info.get("permissions")
    if not isinstance(permissions_raw, list):
        return "could not verify isolated-margin capability: account permissions are missing"
    permissions = {str(item).strip().lower() for item in permissions_raw}
    perm_type = str(account_info.get("permType") or "").strip().lower()
    if any(permission.startswith("copy_futures_") for permission in permissions):
        return (
            "the API key carries copy-trading/elite futures permissions; "
            "Bitget rejects isolated futures orders for this account type"
        )
    if perm_type == "read_only":
        return "the API key is read-only"
    if perm_type != "read_and_write" or account_info.get("permissionsKnown", True) is not True:
        return "could not verify API key write permissions"
    # Other venue adapters emit a normalized futures grant after verifying the key.
    if not (
        "uta_trade" in permissions
        or {"futures_order", "futures_position"} <= permissions
        or ("futures" in permissions and account_info.get("permissionsKnown") is True)
    ):
        return "could not verify API key futures trading permissions"
    return None


def _format_leverage(value: int | float) -> str:
    """Venue-ready leverage string.

    ``str(2.0)`` is ``"2.0"`` and the live API answers ``40020 Parameter
    leverage error`` for it, so whole numbers must lose the decimal point.
    """

    numeric = _strict_uta_float(value, "leverage")
    if numeric <= 0.0:
        raise ValueError("leverage must be positive")
    return _format_order_number(numeric)


_SUCCESS_CODES = {"0", "00000"}
_DEFAULT_TIMEOUT_SECONDS = 30.0
_RETRY_STATUS_CODES = {429, 500, 502, 503, 504}


def _format_order_number(value: _OrderNumber, field: str = "order number") -> str:
    """Serialize one order number without binary float noise.

    ``ContractSpec.round_up_price`` returns a value that is exactly on the
    venue price grid, but formatting it with ``:.12f`` re-expands the binary
    representation: 53007.8 becomes ``53007.800000000003``.  Bitget rejected
    that with ``25610 Order amount does not meet precision requirements`` when
    the 2026-12-06 BTC stop was normalized.  ``repr`` yields the shortest
    decimal that round-trips to the same float, which keeps a grid-aligned
    value grid-aligned on the wire.
    """

    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"{field} is not numeric: {value!r}") from exc
    if not number.is_finite() or number <= 0:
        raise ValueError(f"{field} must be positive and finite")
    # Fixed-point formatting preserves exact digits even beyond context precision.
    text = format(number, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _strict_uta_float(value: Any, field: str) -> float:
    if value is None or value == "":
        raise ValueError(f"{field} is missing")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} is not numeric: {value!r}") from exc
    if not math.isfinite(number):
        raise ValueError(f"{field} is not finite: {value!r}")
    return number


def native_order_fees(payload: Mapping[str, Any]) -> dict[str, float]:
    """Preserve non-USDT evidence without crediting it to a USDT ledger.

    Prefer the component list over the optional, duplicated top-level total.
    The strict parser still validates valuation and raises on unsupported coins.
    """
    details = payload.get("feeDetail")
    components = details if isinstance(details, list) else []
    totals: dict[str, float] = {}
    for row in [*components, payload]:
        if not isinstance(row, Mapping):
            continue
        coin = str(row.get("feeCoin") or "").strip().upper()
        if not coin or coin == "USDT" or (row is payload and coin in totals):
            continue
        try:
            value = _strict_uta_float(row.get("fee"), "native fee")
        except ValueError:
            continue
        totals[coin] = totals.get(coin, 0.0) + value
    # A venue may already have separated the native components from its
    # USDT subtotal. Do not add duplicates when feeDetail is also present.
    native = payload.get("unvalued_fees")
    if isinstance(native, Mapping):
        for name, amount in native.items():
            name = str(name).strip().upper()
            if name and name != "USDT" and name not in totals:
                totals[name] = _strict_uta_float(amount, "native fee")
    return totals


def parse_uta_order_fee(payload: Mapping[str, Any]) -> tuple[float, str]:
    """Null/empty-string-safe UTA v3 fee parser.

    Bitget UTA v3 returns ``feeDetail=[{"fee": "", "feeCoin": ""}]`` on
    zero-fill cancelled limit/post_only orders instead of ``[]``.  Skip those
    empty placeholder entries iff ``cumExecQty == 0``, while keeping missing
    fee evidence on any filled order (``cumExecQty > 0``) a hard ``ValueError``.
    """

    executed_raw = payload.get("cumExecQty")
    executed_qty = 0.0
    if executed_raw not in (None, ""):
        executed_qty = _strict_uta_float(executed_raw, "order cumExecQty for fee")
        if executed_qty < 0.0:
            raise ValueError("order cumExecQty for fee must be non-negative")
    details_raw = payload.get("feeDetail")
    if details_raw in (None, ""):
        details: list[Any] = []
    elif not isinstance(details_raw, list):
        raise ValueError("feeDetail must be an array")
    else:
        details = list(details_raw)
    if executed_qty <= 1e-12 and details:
        filtered: list[Any] = []
        for item in details:
            if (
                isinstance(item, Mapping)
                and item.get("fee") in (None, "")
                and str(item.get("feeCoin") or "").strip().upper() in {"", "USDT"}
            ):
                continue
            filtered.append(item)
        details = filtered
    top_level_fee_raw = payload.get("fee")
    if not details:
        if top_level_fee_raw in (None, ""):
            if executed_qty > 0.0:
                raise ValueError("filled order has no fee evidence")
            return 0.0, ""
        top_level_fee = _strict_uta_float(top_level_fee_raw, "order fee")
        top_level_coin = str(payload.get("feeCoin") or "").strip().upper()
        if not top_level_coin:
            raise ValueError("top-level order fee has no feeCoin")
        if top_level_coin != "USDT":
            raise ValueError(
                f"top-level order fee uses unsupported feeCoin {top_level_coin!r}; "
                "USDT-M fee totals require USDT"
            )
        return top_level_fee, top_level_coin
    total = 0.0
    fee_coin = ""
    for index, row in enumerate(details):
        if not isinstance(row, Mapping):
            raise ValueError(f"feeDetail row {index} must be an object")
        fee = _strict_uta_float(row.get("fee"), f"feeDetail row {index} fee")
        coin = str(row.get("feeCoin") or "").strip().upper()
        if not coin:
            raise ValueError(f"feeDetail row {index} has no feeCoin")
        if coin != "USDT":
            raise ValueError(
                f"feeDetail row {index} uses unsupported feeCoin {coin!r}; "
                "USDT-M fee totals require USDT"
            )
        if fee_coin and coin != fee_coin:
            raise ValueError("feeDetail mixes multiple fee coins")
        fee_coin = coin
        total += fee
    if top_level_fee_raw not in (None, ""):
        top_level_fee = _strict_uta_float(top_level_fee_raw, "order fee")
        top_level_coin = str(payload.get("feeCoin") or "").strip().upper()
        if not top_level_coin:
            raise ValueError("top-level order fee has no feeCoin")
        if top_level_coin != "USDT":
            raise ValueError(
                f"top-level order fee uses unsupported feeCoin {top_level_coin!r}; "
                "USDT-M fee totals require USDT"
            )
        if abs(top_level_fee - total) > max(1e-9, abs(total) * 1e-8):
            raise ValueError(
                "top-level order fee conflicts with the feeDetail total"
            )
    return total, fee_coin


class BitgetCredentialsError(RuntimeError):
    """Raised when live credentials are missing or incomplete."""


@dataclass(frozen=True)
class BitgetCredentials:
    """UTA API credentials plus the demo-trading switch."""

    api_key: str
    secret_key: str
    passphrase: str
    demo: bool = False

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "BitgetCredentials":
        env = os.environ if environ is None else environ
        api_key = str(env.get("ATLAS20_BITGET_API_KEY", "")).strip()
        secret_key = str(env.get("ATLAS20_BITGET_SECRET_KEY", "")).strip()
        passphrase = str(env.get("ATLAS20_BITGET_PASSPHRASE", "")).strip()
        missing = [
            name
            for name, value in (
                ("ATLAS20_BITGET_API_KEY", api_key),
                ("ATLAS20_BITGET_SECRET_KEY", secret_key),
                ("ATLAS20_BITGET_PASSPHRASE", passphrase),
            )
            if not value
        ]
        if missing:
            raise BitgetCredentialsError(
                "missing Bitget credentials: " + ", ".join(missing)
            )
        demo = str(env.get("ATLAS20_BITGET_DEMO", "")).strip().lower() in {
            "1",
            "true",
            "yes",
        }
        return cls(api_key=api_key, secret_key=secret_key, passphrase=passphrase, demo=demo)


def sign_request(
    secret_key: str,
    timestamp_ms: int,
    method: str,
    request_path: str,
    body: str = "",
) -> str:
    """Bitget v2/v3 signature: base64(HMAC-SHA256(secret, ts + METHOD + path + body))."""

    message = f"{timestamp_ms}{method.upper()}{request_path}{body}"
    digest = hmac.new(secret_key.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).digest()
    return base64.b64encode(digest).decode("ascii")


def _strategy_rank(row: Mapping[str, Any]) -> tuple[int, bool]:
    status = str(row.get("status") or row.get("orderStatus") or "").strip().lower()
    child = bool(row.get("executeOrderId"))
    if status in {"success", "triggered", "filled"}:
        return 2, child
    if status in {"cancelled", "canceled", "failed", "rejected", "expired"}:
        return 1, child
    return 0, child


def _merge_strategy_history(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A stale cursor or window overlap must never erase an executed stop."""
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    unidentified: list[dict[str, Any]] = []
    for row in rows:
        order_id = str(row.get("orderId") or "")
        if not order_id:
            unidentified.append(row)
            continue
        key = (str(row.get("symbol") or ""), order_id)
        previous = by_key.get(key)
        if previous is None or previous == row:
            by_key[key] = row
            continue
        old_child = previous.get("executeOrderId")
        new_child = row.get("executeOrderId")
        if old_child and new_child and str(old_child) != str(new_child):
            raise ValueError(f"conflicting strategy executions for {key}")
        winner = max(previous, row, key=_strategy_rank)
        if (old_child or new_child) and not winner.get("executeOrderId"):
            winner = {**winner, "executeOrderId": old_child or new_child}
        by_key[key] = winner
    return [*by_key.values(), *unidentified]


class BitgetPrivateClient:
    """Minimal signed client for the UTA endpoints the executor needs."""

    def __init__(
        self,
        credentials: BitgetCredentials,
        *,
        base_url: str = BITGET_BASE_URL,
        timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
        max_retries: int = 3,
        retry_backoff_seconds: float = 1.0,
        session: requests.Session | None = None,
        now_seconds: float | None = None,
    ) -> None:
        self.credentials = credentials
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.retry_backoff_seconds = retry_backoff_seconds
        self.session = session or requests.Session()
        headers = getattr(self.session, "headers", None)
        if headers is not None:
            headers.update({"User-Agent": "atlas20-live/0.1"})
        self._now_seconds = now_seconds

    def _timestamp_ms(self) -> int:
        now = time.time() if self._now_seconds is None else self._now_seconds
        return int(now * 1000)

    def _headers(self, method: str, request_path: str, body: str) -> dict[str, str]:
        timestamp = self._timestamp_ms()
        headers = {
            "ACCESS-KEY": self.credentials.api_key,
            "ACCESS-SIGN": sign_request(
                self.credentials.secret_key, timestamp, method, request_path, body
            ),
            "ACCESS-TIMESTAMP": str(timestamp),
            "ACCESS-PASSPHRASE": self.credentials.passphrase,
            "Content-Type": "application/json",
            "locale": "en-US",
        }
        if self.credentials.demo:
            headers["paptrading"] = "1"
        return headers

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        body: Mapping[str, Any] | None = None,
    ) -> Any:
        query = urlencode({k: v for k, v in (params or {}).items() if v is not None})
        request_path = f"{path}?{query}" if query else path
        body_text = (
            json.dumps(body, separators=(",", ":"), sort_keys=True) if body is not None else ""
        )
        url = f"{self.base_url}{request_path}"
        is_idempotent = method.upper() == "GET" or (
            method.upper() == "POST"
            and isinstance(body, Mapping)
            and bool(str(body.get("clientOid") or "").strip())
        )
        attempts = max(1, int(self.max_retries)) if is_idempotent else 1
        last_error: Exception | None = None

        for attempt in range(attempts):
            headers = self._headers(method, request_path, body_text)
            try:
                response = self.session.request(
                    method.upper(),
                    url,
                    headers=headers,
                    data=body_text if body is not None else None,
                    timeout=self.timeout_seconds,
                )
            except requests.RequestException as exc:
                last_error = exc
                if attempt + 1 >= attempts:
                    raise BitgetAPIError(
                        f"Bitget {path} request failed: {exc}"
                    ) from exc
                time.sleep(self.retry_backoff_seconds * (2**attempt))
                continue

            if response.ok:
                try:
                    payload = response.json()
                except ValueError as exc:
                    raise BitgetAPIError(f"Bitget {path} returned non-JSON payload") from exc
                if not isinstance(payload, dict):
                    raise BitgetAPIError(f"Bitget {path} returned an unexpected payload")
                code = str(payload.get("code", ""))
                if code not in _SUCCESS_CODES:
                    raise BitgetAPIError(
                        f"Bitget {path} error {code}: {payload.get('msg', '')}"
                    )
                return payload.get("data")

            if response.status_code in _RETRY_STATUS_CODES and attempt + 1 < attempts:
                time.sleep(self.retry_backoff_seconds * (2**attempt))
                continue

            raise BitgetAPIError(
                f"Bitget {path} HTTP {response.status_code}: {response.text[:200]}"
            )

        if last_error is not None:
            raise BitgetAPIError(
                f"Bitget {path} request failed: {last_error}"
            ) from last_error
        raise BitgetAPIError(f"Bitget {path} failed without a response")

    # -- account state -------------------------------------------------

    def account_info(self) -> dict[str, Any]:
        """API-key permissions and trader/account classification."""

        data = self._request("GET", "/api/v3/account/info")
        if not isinstance(data, dict):
            raise BitgetAPIError("Bitget account info payload is not an object")
        return dict(data)

    def account_assets(self) -> dict[str, Any]:
        """Unified-account equity and margin summary."""

        data = self._request("GET", "/api/v3/account/assets")
        if not isinstance(data, dict):
            raise BitgetAPIError("Bitget account assets payload is not an object")
        return dict(data)

    def fee_rate(
        self,
        *,
        symbol: str = "BTCUSDT",
        category: str = UTA_CATEGORY,
    ) -> dict[str, Any]:
        """Effective maker/taker fee rates on this UTA v3 account."""

        data = self._request(
            "GET",
            "/api/v3/account/fee-rate",
            params={"category": category, "symbol": symbol},
        )
        if not isinstance(data, dict):
            raise BitgetAPIError("Bitget fee-rate payload is not an object")
        return dict(data)

    def current_positions(
        self,
        *,
        symbol: str | None = None,
        pos_side: str | None = None,
        category: str = UTA_CATEGORY,
    ) -> list[dict[str, Any]]:
        """Open positions for the category, optionally filtered to one symbol."""

        try:
            return self._cursor_all(
                "/api/v3/position/current-position",
                params={"category": category, "symbol": symbol, "posSide": pos_side},
            )
        except BitgetAPIError as exc:
            raise BitgetAPIError(f"Bitget current-position: {exc}") from exc

    def position_history(
        self,
        *,
        category: str = UTA_CATEGORY,
        symbol: str | None = None,
        start_time_ms: int | None = None,
        end_time_ms: int | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Closed position cycles with their final cumulative funding."""

        return self._cursor_all(
            "/api/v3/position/history-position",
            params={
                "category": category,
                "symbol": symbol,
                "startTime": start_time_ms,
                "endTime": end_time_ms,
                "limit": int(limit),
            },
        )

    # -- account / position settings -----------------------------------

    def set_hold_mode(self, hold_mode: str = "one_way_mode") -> Any:
        return self._request(
            "POST",
            "/api/v3/account/set-hold-mode",
            body={"holdMode": hold_mode},
        )

    def set_leverage(
        self,
        symbol: str,
        leverage: int | float,
        *,
        pos_side: str | None = "long",
        margin_mode: str = "isolated",
        category: str = UTA_CATEGORY,
        long_leverage: int | float | None = None,
        short_leverage: int | float | None = None,
    ) -> Any:
        """Set leverage for one symbol.

        Two live facts shape this call (verified against the real venue on
        2026-10-10):

        * Hedge ("double-side hold") accounts reject the plain ``leverage``
          field for isolated futures - the API answers ``25200
          DOUBLE_SIDE_HOLD ... validation error``.  Pass ``long_leverage`` /
          ``short_leverage`` (or both) and the per-side fields are sent
          instead.
        * The docs mark ``posSide`` as required for isolated margin, hence the
          default; pass ``pos_side=None`` to send neither ``posSide`` nor a
          per-side leverage.

        Setting the isolated config is necessary but **not sufficient**: the
        symbol config exists while orders still open crossed whenever the key
        or the account cannot hold isolated futures.  See
        :meth:`place_order`.
        """

        body: dict[str, Any] = {
            "category": category,
            "symbol": symbol,
            "leverage": _format_leverage(leverage),
            "marginMode": margin_mode,
        }
        if long_leverage is None and short_leverage is None:
            if pos_side is not None:
                body["posSide"] = pos_side
        else:
            body["longLeverage"] = _format_leverage(
                leverage if long_leverage is None else long_leverage
            )
            body["shortLeverage"] = _format_leverage(
                leverage if short_leverage is None else short_leverage
            )
        return self._request("POST", "/api/v3/account/set-leverage", body=body)

    def set_margin(
        self,
        symbol: str,
        amount: float,
        *,
        pos_side: str | None = "long",
        operation: str = "add",
        category: str = UTA_CATEGORY,
    ) -> Any:
        """Add or remove isolated margin. ``operation`` is ``add`` or ``remove``.

        Only meaningful for an *isolated* leg: called against a crossed
        position the venue answers ``40731`` (live, 2026-10-10).
        """

        if operation not in {"add", "remove"}:
            raise ValueError("operation must be 'add' or 'remove'")
        if not math.isfinite(amount) or amount <= 0.0:
            raise ValueError("amount must be positive and finite")
        amount_text = f"{amount:.8f}".rstrip("0").rstrip(".")
        if amount_text == "0":
            raise ValueError("amount is below the venue precision")
        body: dict[str, Any] = {
            "category": category,
            "symbol": symbol,
            "operation": operation,
            "amount": amount_text,
        }
        if pos_side is not None:
            body["posSide"] = pos_side
        return self._request("POST", "/api/v3/account/set-margin", body=body)

    # -- orders ---------------------------------------------------------

    def account_settings(self) -> dict[str, Any]:
        """Account-level settings: ``accountLevel``, ``holdMode``, symbol configs."""

        data = self._request("GET", "/api/v3/account/settings")
        if not isinstance(data, dict):
            raise BitgetAPIError("Bitget account settings payload is not an object")
        return dict(data)

    def hold_mode(self) -> str:
        """``hedge_mode`` or ``one_way_mode`` as reported by the venue."""

        mode = str(self.account_settings().get("holdMode") or "").strip().lower()
        if mode not in {"hedge_mode", "one_way_mode"}:
            raise BitgetAPIError(f"Bitget account settings have invalid holdMode {mode!r}")
        return mode

    # -- orders ---------------------------------------------------------

    def place_order(
        self,
        *,
        symbol: str,
        qty: _OrderNumber,
        side: str,
        order_type: str = "market",
        pos_side: str | None = "long",
        reduce_only: bool = False,
        client_oid: str | None = None,
        margin_mode: str | None = None,
        price: _OrderNumber | None = None,
        time_in_force: str | None = None,
        stop_loss: _OrderNumber | None = None,
        sl_trigger_by: str = MARK_PRICE_TRIGGER,
        sl_order_type: str = "market",
        category: str = UTA_CATEGORY,
    ) -> dict[str, Any]:
        """Place one futures order.  Market orders omit ``price``.

        Three facts were verified against the live venue on 2026-10-10:

        * ``marginMode`` **is** part of the UTA v3 order body (``crossed`` or
          ``isolated``; "if not provided, defaults to cross margin").  It is
          omitted by default here because ``isolated`` is refused with ``25200
          fixedMargin not support`` on keys/accounts that cannot hold isolated
          futures - the same request without the field fills in *crossed*.
        * Hedge ("double-side hold") accounts require ``posSide`` for futures
          orders; pass ``pos_side=None`` for one-way accounts, which reject it.
        * Hedge accounts reject ``posSide`` and ``reduceOnly`` together
          (``25238``), so closing a leg is a plain opposite-side order there.
          Use :meth:`close_position` instead of hand-rolling it.
        """

        if side not in {"buy", "sell"}:
            raise ValueError("side must be 'buy' or 'sell'")
        if order_type not in {"limit", "market"}:
            raise ValueError("order_type must be 'limit' or 'market'")
        if sl_trigger_by != MARK_PRICE_TRIGGER:
            raise ValueError(f"sl_trigger_by must be {MARK_PRICE_TRIGGER!r}")
        if sl_order_type not in {"market", "limit"}:
            raise ValueError("sl_order_type must be 'market' or 'limit'")
        body: dict[str, Any] = {
            "category": category,
            "symbol": symbol,
            "qty": _format_order_number(qty, "qty"),
            "side": side,
            "orderType": order_type,
        }
        if pos_side is not None:
            body["posSide"] = pos_side
        if margin_mode is not None:
            body["marginMode"] = margin_mode
        if order_type == "limit":
            if price is None:
                raise ValueError("limit orders require a positive price")
            body["price"] = _format_order_number(price, "price")
        if time_in_force is not None:
            tif = str(time_in_force).strip().lower()
            if tif not in {"gtc", "ioc", "fok", "post_only", "rpi"}:
                raise ValueError(f"invalid time_in_force: {time_in_force!r}")
            body["timeInForce"] = tif
        if reduce_only:
            body["reduceOnly"] = "yes"
        if stop_loss is not None:
            body["stopLoss"] = _format_order_number(stop_loss, "stop_loss")
            body["slTriggerBy"] = sl_trigger_by
            body["slOrderType"] = sl_order_type
        if client_oid:
            body["clientOid"] = client_oid
        data = self._request("POST", "/api/v3/trade/place-order", body=body)
        if isinstance(data, dict):
            return dict(data)
        return {"raw": data}

    def order_info(
        self,
        *,
        order_id: str | None = None,
        client_oid: str | None = None,
        symbol: str | None = None,
    ) -> dict[str, Any]:
        """Validate the requested identity locally. UTA only takes one ID on the wire."""

        if bool(order_id) == bool(client_oid):
            raise ValueError("order_id or client_oid (exactly one) is required")
        data = self._request(
            "GET",
            "/api/v3/trade/order-info",
            params={"orderId": order_id, "clientOid": client_oid},
        )
        if data is None or data == {}:
            return {}
        if not isinstance(data, dict):
            raise BitgetAPIError("Bitget order detail payload is not an object")
        field, expected = ("orderId", order_id) if order_id else ("clientOid", client_oid)
        if data.get(field) is None or str(data[field]) != str(expected):
            raise ValueError(f"Bitget order identity mismatch for {field}")
        if symbol is not None and (
            not symbol.isascii() or not symbol or data.get("symbol") != symbol.upper()
        ):
            raise ValueError("Bitget order identity mismatch for symbol")
        return dict(data)

    def cancel_order(
        self,
        *,
        order_id: str | None = None,
        client_oid: str | None = None,
        category: str = UTA_CATEGORY,
    ) -> dict[str, Any]:
        """Cancel one unfilled or partially filled order."""

        if bool(order_id) == bool(client_oid):
            raise ValueError("order_id or client_oid (exactly one) is required")
        body: dict[str, Any] = {"category": category}
        if order_id:
            body["orderId"] = order_id
        else:
            body["clientOid"] = client_oid
        data = self._request("POST", "/api/v3/trade/cancel-order", body=body)
        return dict(data) if isinstance(data, dict) else {}

    def modify_strategy_order(
        self,
        *,
        order_id: str | None = None,
        client_oid: str | None = None,
        qty: _OrderNumber | None = None,
        stop_loss: _OrderNumber | None = None,
        sl_trigger_by: str = MARK_PRICE_TRIGGER,
        sl_order_type: str = "market",
    ) -> dict[str, Any]:
        """Modify one pending TPSL/strategy order by exact venue identity."""

        if bool(order_id) == bool(client_oid):
            raise ValueError("order_id or client_oid (exactly one) is required")
        if qty is None and stop_loss is None:
            raise ValueError("qty or stop_loss is required")
        if sl_trigger_by != MARK_PRICE_TRIGGER:
            raise ValueError(f"sl_trigger_by must be {MARK_PRICE_TRIGGER!r}")
        if sl_order_type not in {"market", "limit"}:
            raise ValueError("sl_order_type must be 'market' or 'limit'")
        body: dict[str, Any] = {}
        if order_id:
            body["orderId"] = order_id
        else:
            body["clientOid"] = client_oid
        if qty is not None:
            body["qty"] = _format_order_number(qty, "qty")
        if stop_loss is not None:
            body["stopLoss"] = _format_order_number(stop_loss, "stop_loss")
            body["slTriggerBy"] = sl_trigger_by
            body["slOrderType"] = sl_order_type
        data = self._request("POST", "/api/v3/trade/modify-strategy-order", body=body)
        return dict(data) if isinstance(data, dict) else {}

    def cancel_strategy_order(
        self,
        *,
        order_id: str | None = None,
        client_oid: str | None = None,
    ) -> dict[str, Any]:
        """Cancel one exact pending strategy order."""

        if bool(order_id) == bool(client_oid):
            raise ValueError("order_id or client_oid (exactly one) is required")
        body = {"orderId": order_id} if order_id else {"clientOid": client_oid}
        data = self._request("POST", "/api/v3/trade/cancel-strategy-order", body=body)
        return dict(data) if isinstance(data, dict) else {}

    @staticmethod
    def _cursor_rows(data: Any) -> tuple[list[dict[str, Any]], str | None]:
        if isinstance(data, dict):
            if "list" not in data:
                raise BitgetAPIError("Bitget paginated payload has no list")
            rows = data.get("list")
            if rows is None:
                rows = []
            cursor = data.get("cursor")
        elif isinstance(data, list):
            rows = data
            cursor = None
        else:
            raise BitgetAPIError("Bitget paginated payload is not a list or object")
        if not isinstance(rows, list):
            raise BitgetAPIError("Bitget paginated list is not an array")
        parsed_rows: list[dict[str, Any]] = []
        for index, row in enumerate(rows):
            if not isinstance(row, dict):
                raise BitgetAPIError(
                    f"Bitget paginated row {index} is not an object"
                )
            parsed_rows.append(dict(row))
        return (
            parsed_rows,
            str(cursor) if cursor not in (None, "") else None,
        )

    def _cursor_all(
        self,
        path: str,
        *,
        params: Mapping[str, Any],
        max_pages: int = 20,
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        for _ in range(max_pages):
            page_params = dict(params)
            if cursor is not None:
                page_params["cursor"] = cursor
            page, next_cursor = self._cursor_rows(
                self._request("GET", path, params=page_params)
            )
            rows.extend(page)
            if next_cursor is None:
                return rows
            if next_cursor in seen_cursors or next_cursor == cursor:
                raise BitgetAPIError(f"Bitget {path} returned a repeated cursor")
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        raise BitgetAPIError(f"Bitget {path} exceeded {max_pages} cursor pages")

    def unfilled_orders(
        self,
        *,
        category: str = UTA_CATEGORY,
        symbol: str | None = None,
        start_time_ms: int | None = None,
        end_time_ms: int | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Open or partially filled orders, following every cursor page."""

        return self._cursor_all(
            "/api/v3/trade/unfilled-orders",
            params={
                "category": category,
                "symbol": symbol,
                "startTime": start_time_ms,
                "endTime": end_time_ms,
                "limit": int(limit),
            },
        )

    def unfilled_strategy_orders(
        self,
        *,
        category: str = UTA_CATEGORY,
        strategy_type: str | None = None,
    ) -> list[dict[str, Any]]:
        """Open TPSL/strategy orders, including live position stops."""

        return self._cursor_all(
            "/api/v3/trade/unfilled-strategy-orders",
            params={"category": category, "type": strategy_type},
        )

    def strategy_order_history(
        self,
        *,
        category: str = UTA_CATEGORY,
        symbol: str | None = None,
        start_time_ms: int | None = None,
        end_time_ms: int | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Closed/triggered TPSL strategy orders, chunked across <=30d windows."""

        windows: list[tuple[int | None, int | None]]
        if start_time_ms is None or end_time_ms is None:
            windows = [(start_time_ms, end_time_ms)]
        else:
            if end_time_ms < start_time_ms:
                raise ValueError("end_time_ms must not precede start_time_ms")
            window_ms = 30 * 86_400_000
            windows = [
                (start, min(start + window_ms, end_time_ms))
                for start in range(start_time_ms, end_time_ms, window_ms)
            ]
        rows: list[dict[str, Any]] = []
        for start, end in windows:
            rows.extend(
                self._cursor_all(
                    "/api/v3/trade/history-strategy-orders",
                    params={
                        "category": category,
                        "symbol": symbol,
                        "startTime": start,
                        "endTime": end,
                        "limit": int(limit),
                    },
                )
            )
        return _merge_strategy_history(rows)

    def order_history(
        self,
        *,
        category: str = UTA_CATEGORY,
        symbol: str | None = None,
        start_time_ms: int | None = None,
        end_time_ms: int | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Recent orders with fills and fees for one <=30-day query window."""

        return self._cursor_all(
            "/api/v3/trade/history-orders",
            params={
                "category": category,
                "symbol": symbol,
                "startTime": start_time_ms,
                "endTime": end_time_ms,
                "limit": int(limit),
            },
        )

    def order_history_all(
        self,
        *,
        category: str = UTA_CATEGORY,
        symbol: str | None = None,
        start_time_ms: int,
        end_time_ms: int,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Query up to 90 days, respecting Bitget's 30-day per-query limit."""

        if end_time_ms < start_time_ms:
            raise ValueError("end_time_ms must not precede start_time_ms")
        if end_time_ms == start_time_ms:
            return []
        window_ms = 30 * 86_400_000
        rows: list[dict[str, Any]] = []
        cursor_start = start_time_ms
        while cursor_start < end_time_ms:
            cursor_end = min(cursor_start + window_ms, end_time_ms)
            rows.extend(
                self.order_history(
                    category=category,
                    symbol=symbol,
                    start_time_ms=cursor_start,
                    end_time_ms=cursor_end,
                    limit=limit,
                )
            )
            cursor_start = cursor_end
        by_id: dict[str, dict[str, Any]] = {}
        unidentified: list[dict[str, Any]] = []
        for row in rows:
            order_id = str(row.get("orderId") or "")
            if order_id:
                # Adjacent inclusive windows can repeat an order. Do not
                # let page order decide which of two different fills wins.
                if order_id in by_id and by_id[order_id] != row:
                    raise ValueError(f"conflicting order history for orderId {order_id}")
                by_id[order_id] = row
            else:
                unidentified.append(row)
        return [*by_id.values(), *unidentified]

    def close_position(
        self,
        *,
        symbol: str,
        qty: _OrderNumber,
        pos_side: str = "long",
        hold_mode: str | None = None,
        order_type: str = "market",
        price: _OrderNumber | None = None,
        client_oid: str | None = None,
        category: str = UTA_CATEGORY,
    ) -> dict[str, Any]:
        """Flatten (or reduce) one leg the way the account's hold mode expects.

        ``hold_mode`` is read from the venue when it is not supplied.  Hedge
        accounts close with ``posSide`` and no ``reduceOnly`` (the combination
        is rejected with ``25238``); one-way accounts close with
        ``reduceOnly=yes`` and no ``posSide``.
        """

        mode = self.hold_mode() if hold_mode is None else str(hold_mode)
        if mode.lower() not in {"hedge_mode", "one_way_mode"}:
            raise ValueError("invalid hold mode for close")
        pos_side = str(pos_side).lower()
        if pos_side not in {"long", "short"}:
            raise ValueError("invalid position side for close")
        hedging = mode.lower() == "hedge_mode"
        side = "buy" if pos_side == "short" else "sell"
        return self.place_order(
            symbol=symbol,
            qty=qty,
            side=side,
            pos_side=pos_side if hedging else None,
            reduce_only=not hedging,
            order_type=order_type,
            price=price,
            client_oid=client_oid,
            category=category,
        )


__all__ = [
    "BitgetCredentials",
    "BitgetCredentialsError",
    "BitgetPrivateClient",
    "MARK_PRICE_TRIGGER",
    "account_fingerprint",
    "account_state_binding_issue",
    "isolated_margin_capability_error",
    "parse_uta_order_fee",
    "UTA_CATEGORY",
    "_format_leverage",
    "sign_request",
]
