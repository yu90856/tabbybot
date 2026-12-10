"""Read-only auction quotes. Official GET only; never buy, sell, list or cancel."""

from __future__ import annotations

import json
import logging
import math
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from tabbybot.client import ClientError, fetch_official_get, fetch_shop_payload
from tabbybot.protocol import product_display_name
from tabbybot.quests import QUALITY_LABELS, quality_rank

TAIPEI = ZoneInfo("Asia/Taipei")
SNAPSHOT_PATH = Path.home() / ".tabbybot" / "market_snapshots.jsonl"
TRADES_PATH = Path.home() / ".tabbybot" / "market_inferred.jsonl"
ENDPOINTS_PATH = Path.home() / ".tabbybot" / "market_endpoints.json"
SNAPSHOT_INTERVAL_SEC = 600
SNAPSHOT_KEEP_DAYS = 14
TRADES_KEEP_DAYS = 90
MAX_PAGES = 400
PAGE_PAUSE_SEC = 0.05

# One-time GET probes only. Mutating shop paths are intentionally absent.
DISCOVERY_PATHS = (
    "/shop/listings",
    "/shop/listing-settings",
    "/shop/history",
    "/shop/sales",
    "/shop/trades",
    "/english-auctions",
    "/boss-auctions",
)

log = logging.getLogger(__name__)
_io_lock = threading.Lock()

TokenFn = Callable[[], str]


def now_taipei() -> datetime:
    return datetime.now(TAIPEI)


def now_text(moment: datetime | None = None) -> str:
    return (moment or now_taipei()).strftime("%Y-%m-%d %H:%M:%S")


def _parse_time(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        try:
            ts = float(value)
        except (TypeError, ValueError):
            return None
        if ts > 1e12:
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts, TAIPEI)
        except (OSError, OverflowError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
            try:
                moment = datetime.strptime(text, fmt)
                break
            except ValueError:
                moment = None
        if moment is None:
            return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=TAIPEI)
    return moment.astimezone(TAIPEI)


def _quality_label(row: dict[str, Any]) -> str:
    code = str(row.get("qualityCode") or row.get("quality") or row.get("rarity") or "").strip()
    rank = quality_rank(row) if any(row.get(k) for k in ("qualityCode", "quality", "rarity")) else 0
    label = QUALITY_LABELS.get(rank, "")
    if code and label:
        return f"{label}（{code}）" if code.upper() not in {f"L{rank}", label} else label
    return label or code or "未知"


def _item_code(product: dict[str, Any]) -> str:
    item = product.get("item") if isinstance(product.get("item"), dict) else {}
    for source in (product, item):
        for key in ("itemCode", "code", "item_code", "definitionCode", "equipmentCode"):
            value = source.get(key)
            if value is not None and str(value).strip():
                return str(value).strip()
    return ""


def _seller(product: dict[str, Any]) -> str:
    for key in (
        "sellerName", "sellerPlayerName", "playerName", "ownerName",
        "seller", "owner", "listedBy", "merchantName", "sellerId",
    ):
        value = product.get(key)
        if isinstance(value, dict):
            for inner in ("name", "playerName", "displayName"):
                if value.get(inner):
                    return str(value[inner])
        elif value is not None and str(value).strip():
            text = str(value).strip()
            if text.startswith("0x") and len(text) >= 10:
                return text[:6] + "…" + text[-4:]
            return text
    return ""


def _expires(product: dict[str, Any]) -> str:
    for key in ("expiresAt", "expireAt", "expires_at", "endAt", "endsAt", "listedUntil", "expiredAt"):
        raw = product.get(key)
        if raw in (None, ""):
            continue
        moment = _parse_time(raw)
        if moment is not None:
            return now_text(moment)
        if not getattr(_expires, "_logged", False):
            _expires._logged = True
            log.info("無法解析到期時間欄位 %s 的值型別 %s", key, type(raw).__name__)
    return ""


def normalize_listing(product: dict[str, Any]) -> dict[str, Any] | None:
    try:
        product_id = product.get("id")
        if isinstance(product_id, bool) or int(product_id) <= 0:
            return None
        price = float(product.get("price"))
    except (TypeError, ValueError, OverflowError):
        return None
    if price != price or price < 0:
        return None
    item = product.get("item") if isinstance(product.get("item"), dict) else {}
    name = product_display_name(product) or product_display_name(item) or f"#{int(product_id)}"
    quality_code = str(product.get("qualityCode") or item.get("qualityCode") or product.get("quality") or "").strip()
    return {
        "id": int(product_id),
        "price": price,
        "name": name,
        "code": _item_code(product) or _item_code(item),
        "quality": _quality_label(product if product.get("qualityCode") or product.get("quality") else {**item, **product}),
        "quality_code": quality_code,
        "seller": _seller(product),
        "expires_at": _expires(product),
        "state": str(product.get("state") or ""),
        "reserved": bool(product.get("reserved")),
        "quantity": product.get("quantity") or product.get("count") or 1,
    }


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def _round_price(value: float | None) -> float | None:
    if value is None:
        return None
    if value == int(value):
        return int(value)
    return round(value, 8)


def _item_key(row: dict[str, Any]) -> str:
    code = (row.get("code") or "").strip().lower()
    name = (row.get("name") or "").strip().lower()
    quality = (row.get("quality_code") or row.get("quality") or "").strip().lower()
    base = code or name or "?"
    return f"{base}|{quality}"


def _matches_query(row: dict[str, Any], needle: str) -> bool:
    if not needle:
        return True
    blob = " ".join(str(row.get(k) or "") for k in ("name", "code", "quality", "quality_code", "seller")).lower()
    return needle in blob


def _append_jsonl(path: Path, row: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with _io_lock, path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def _read_jsonl(path: Path, since: datetime | None = None) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return rows
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(item, dict):
            continue
        if since is not None:
            moment = _parse_time(item.get("time"))
            if moment is not None and moment < since:
                continue
        rows.append(item)
    return rows


def _prune_jsonl(path: Path, keep_days: int) -> None:
    if not path.is_file():
        return
    cutoff = now_taipei() - timedelta(days=keep_days)
    rows = _read_jsonl(path)
    kept = []
    for item in rows:
        moment = _parse_time(item.get("time"))
        if moment is None or moment >= cutoff:
            kept.append(item)
    if len(kept) == len(rows):
        return
    with _io_lock, path.open("w", encoding="utf-8") as fh:
        for item in kept:
            fh.write(json.dumps(item, ensure_ascii=False) + "\n")


def summarize_listings(listings: list[dict[str, Any]], needle: str = "") -> list[dict[str, Any]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in listings:
        if not _matches_query(row, needle):
            continue
        groups.setdefault(_item_key(row), []).append(row)
    summary = []
    for key, rows in groups.items():
        prices = [float(r["price"]) for r in rows]
        latest = rows[-1]
        summary.append({
            "key": key,
            "name": latest.get("name") or "",
            "code": latest.get("code") or "",
            "quality": latest.get("quality") or "",
            "quality_code": latest.get("quality_code") or "",
            "count": len(rows),
            "low": _round_price(min(prices)),
            "median": _round_price(_median(prices)),
            "high": _round_price(max(prices)),
            "recent": _round_price(prices[-1]),
        })
    summary.sort(key=lambda item: (item["low"] if item["low"] is not None else math.inf, item["name"], item["quality"]))
    return summary


def rarity_counts(listings: list[dict[str, Any]], needle: str = "") -> list[dict[str, Any]]:
    counts: dict[str, int] = {}
    for row in listings:
        if not _matches_query(row, needle):
            continue
        label = row.get("quality") or "未知"
        counts[label] = counts.get(label, 0) + 1
    return [{"quality": key, "count": value} for key, value in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]


def _nested_maps(item: dict[str, Any]) -> list[dict[str, Any]]:
    rows = [item]
    for key in ("product", "item", "listing", "equipment", "payload", "data"):
        value = item.get(key)
        if isinstance(value, dict):
            rows.append(value)
    return rows


def _settlement_rows(payload: dict[str, Any]) -> list[dict[str, Any]]:
    raw = payload.get("settlements")
    if not isinstance(raw, list):
        return []
    if raw and isinstance(raw[0], dict):
        log.info("個人結算欄位：%s", sorted(str(k) for k in raw[0].keys())[:40])
    rows = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        sources = _nested_maps(item)
        price = None
        for source in sources:
            for key in ("price", "amount", "total", "value", "soldPrice", "payout"):
                if source.get(key) is not None:
                    price = source.get(key)
                    break
            if price is not None:
                break
        try:
            price_value = float(price) if price is not None else None
        except (TypeError, ValueError):
            price_value = None
        name = ""
        code = ""
        quality_src = item
        for source in sources:
            name = name or product_display_name(source)
            code = code or _item_code(source)
            if source.get("qualityCode") or source.get("quality"):
                quality_src = source
        when = None
        for source in sources:
            for key in ("time", "soldAt", "settledAt", "completedAt", "createdAt", "fulfilledAt", "updatedAt"):
                if source.get(key) is not None:
                    when = source.get(key)
                    break
            if when is not None:
                break
        moment = _parse_time(when)
        status = str(item.get("status") or "").strip()
        reason = str(item.get("reason") or "").strip()
        label = "個人結算"
        if status or reason:
            label += "（" + " / ".join(part for part in (status, reason) if part) + "）"
        net = item.get("net")
        fee = item.get("fee")
        note = "自己的訂單結算金額，沒有商品名稱，不是全場成交紀錄"
        try:
            if net is not None:
                note += f"；到帳 { _round_price(float(net)) }"
            if fee is not None:
                note += f"；手續費 { _round_price(float(fee)) }"
        except (TypeError, ValueError):
            pass
        rows.append({
            "time": now_text(moment) if moment else "",
            "name": name or label,
            "code": code,
            "quality": _quality_label(quality_src) if name else "",
            "price": _round_price(price_value) if price_value is not None else None,
            "kind": "settlement",
            "source": "official",
            "note": note,
        })
    return rows


def infer_trades(previous: list[dict[str, Any]], current: list[dict[str, Any]], seen_at: str) -> list[dict[str, Any]]:
    current_ids = {row["id"] for row in current if row.get("id") is not None}
    now = _parse_time(seen_at) or now_taipei()
    found: list[dict[str, Any]] = []
    for row in previous:
        listing_id = row.get("id")
        if listing_id is None or listing_id in current_ids:
            continue
        expires = _parse_time(row.get("expires_at"))
        if expires is not None and now >= expires:
            kind = "inferred_expired"
            note = "推測下架或到期（上架已消失且已過到期時間；不是確認成交）"
        elif expires is not None:
            kind = "inferred_sale"
            note = "推測成交（上架在到期前消失；不是伺服器確認的成交）"
        else:
            kind = "inferred_gone"
            note = "推測成交或下架（只看到上架消失，伺服器沒有成交紀錄）"
        found.append({
            "time": seen_at,
            "id": listing_id,
            "name": row.get("name") or "",
            "code": row.get("code") or "",
            "quality": row.get("quality") or "",
            "quality_code": row.get("quality_code") or "",
            "price": row.get("price"),
            "seller": row.get("seller") or "",
            "kind": kind,
            "source": "inferred",
            "note": note,
        })
    return found


class MarketQuotes:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.running = False
        self.error = ""
        self.summary = "尚未讀取商城"
        self.updated_at = ""
        self.listings: list[dict[str, Any]] = []
        self.payload_keys: list[str] = []
        self.endpoints: dict[str, Any] = {}
        self.official_history = False
        self.has_personal_settlements = False
        self.settlements: list[dict[str, Any]] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._token_fn: TokenFn | None = None
        self._config = None
        self._discovered = False

    def state_payload(self) -> dict[str, Any]:
        with self.lock:
            return {
                "running": self.running,
                "summary": self.summary,
                "updated_at": self.updated_at,
                "listing_count": len(self.listings),
                "error": self.error,
                "official_history": self.official_history,
                "has_personal_settlements": self.has_personal_settlements,
            }

    def ensure_started(self, config: Any, token_fn: TokenFn) -> None:
        self._config = config
        self._token_fn = token_fn
        with self.lock:
            if self.running and self._thread is not None and self._thread.is_alive():
                return
            self._stop = threading.Event()
            self.running = True
            self.error = ""
        self._thread = threading.Thread(target=self._worker, daemon=True, name="tabbybot-market-quotes")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self.running = False

    def refresh_now(self) -> dict[str, Any]:
        if self._config is None or self._token_fn is None:
            raise ClientError("尚未登入，無法讀取商城")
        return self._snapshot(force_discover=False)

    def quotes(self, item: str = "") -> dict[str, Any]:
        needle = (item or "").strip().lower()
        with self.lock:
            listings = list(self.listings)
            settlements = list(self.settlements)
            updated_at = self.updated_at
            summary_text = self.summary
            error = self.error
            official_history = self.official_history
            endpoints = dict(self.endpoints)
            payload_keys = list(self.payload_keys)
        trades = [row for row in _read_jsonl(TRADES_PATH, since=now_taipei() - timedelta(days=TRADES_KEEP_DAYS)) if _matches_query(row, needle)]
        trades.reverse()
        personal = [row for row in settlements if _matches_query(row, needle)]
        visible = [row for row in listings if _matches_query(row, needle)]
        return {
            "ok": True,
            "updated_at": updated_at,
            "summary": summary_text,
            "error": error,
            "query": item or "",
            "official_trade_history": official_history,
            "payload_keys": payload_keys,
            "endpoints": endpoints,
            "listing_count": len(visible),
            "listing_total": len(listings),
            "groups": summarize_listings(listings, needle),
            "rarity": rarity_counts(listings, needle),
            "listings": visible[:2000],
            "trades": (personal + trades)[:150],
            "limits": (
                "伺服器沒有提供全場成交或歷史行情。"
                "目前價格來自當前上架；消失的上架會標成「推測」，不是確認成交。"
                + ("若有個人結算，只代表自己的出售結果。" if personal or self.has_personal_settlements else "")
            ),
        }

    def _worker(self) -> None:
        log.info("開始讀取拍賣行情（只讀，不會買、賣或上架），每 %s 秒備份一次上架。", SNAPSHOT_INTERVAL_SEC)
        first = True
        while not self._stop.is_set():
            try:
                self._snapshot(force_discover=first)
                first = False
                self.error = ""
            except Exception as exc:
                self.error = f"{type(exc).__name__}: {exc}"
                log.error("拍賣行情讀取失敗：%s", type(exc).__name__)
            if self._stop.wait(SNAPSHOT_INTERVAL_SEC):
                break
        self.running = False

    def _snapshot(self, *, force_discover: bool) -> dict[str, Any]:
        if self._config is None or self._token_fn is None:
            raise ClientError("尚未登入，無法讀取商城")
        token = self._token_fn()
        if force_discover or not self._discovered:
            self._discover(token)
        payload, products = self._load_catalog(token)
        listings = []
        for product in products:
            row = normalize_listing(product)
            if row is not None:
                listings.append(row)
        listings.sort(key=lambda item: (item["price"], item["name"], item["id"]))
        seen_at = now_text()
        keys = sorted(str(k) for k in payload.keys())
        settlements = _settlement_rows(payload)
        previous = []
        with self.lock:
            previous = list(self.listings)
        inferred = infer_trades(previous, listings, seen_at) if previous else []
        snapshot = {
            "time": seen_at,
            "count": len(listings),
            "keys": keys,
            "listings": listings,
        }
        _append_jsonl(SNAPSHOT_PATH, snapshot)
        for row in inferred:
            _append_jsonl(TRADES_PATH, row)
        try:
            _prune_jsonl(SNAPSHOT_PATH, SNAPSHOT_KEEP_DAYS)
            _prune_jsonl(TRADES_PATH, TRADES_KEEP_DAYS)
        except OSError:
            pass
        summary = f"目前上架 {len(listings)} 件，更新於 {seen_at}（台北時間）"
        if inferred:
            summary += f"，本輪推測消失 {len(inferred)} 件"
        with self.lock:
            self.listings = listings
            self.payload_keys = keys
            self.settlements = settlements
            self.has_personal_settlements = bool(settlements)
            self.updated_at = seen_at
            self.summary = summary
            self.error = ""
        log.info("拍賣行情已更新：%s", summary)
        return self.quotes()

    def _load_catalog(self, token: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        assert self._config is not None
        payload = None
        last_error: Exception | None = None
        used_query: dict[str, Any] | None = None
        for query in ({"page": 0, "pageSize": 200}, {"page": 0}, None):
            try:
                payload = fetch_shop_payload(self._config, token, query)
                used_query = query
                break
            except ClientError as exc:
                last_error = exc
        if payload is None:
            raise last_error or ClientError("商城讀取失敗")
        products = [item for item in (payload.get("products") or []) if isinstance(item, dict)]
        if products:
            log.info("商城商品欄位：%s", sorted(str(k) for k in products[0].keys())[:40])
        pagination = payload.get("pagination") if isinstance(payload.get("pagination"), dict) else {}
        if pagination:
            log.info("商城分頁：%s（查詢 %s）", pagination, used_query)
        total = pagination.get("total")
        page = pagination.get("page")
        page_size = pagination.get("pageSize") or pagination.get("page_size")
        try:
            total_n = int(total) if total is not None else None
            page_n = int(page) if page is not None else 0
            size_n = int(page_size) if page_size else (len(products) or 6)
        except (TypeError, ValueError):
            total_n, page_n, size_n = None, 0, len(products) or 6
        if total_n is not None and total_n > len(products) and size_n > 0:
            # Walk remaining pages; keep this rare (once per snapshot interval).
            import time as time_mod
            seen_ids = {item.get("id") for item in products}
            next_page = page_n + 1
            while len(products) < total_n and next_page < MAX_PAGES:
                time_mod.sleep(PAGE_PAUSE_SEC)
                query = {"page": next_page}
                if used_query and "pageSize" in used_query:
                    query["pageSize"] = used_query["pageSize"]
                more = fetch_shop_payload(self._config, token, query)
                rows = [item for item in (more.get("products") or []) if isinstance(item, dict)]
                if not rows:
                    break
                added = 0
                for item in rows:
                    ident = item.get("id")
                    if ident in seen_ids:
                        continue
                    seen_ids.add(ident)
                    products.append(item)
                    added += 1
                if added == 0:
                    break
                next_page += 1
            if total_n is not None and len(products) < total_n:
                log.warning("商城上架未讀完：已取 %s / %s", len(products), total_n)
        # Optional alternate catalog, only if discovery said it works.
        listings_info = self.endpoints.get("/shop/listings") or {}
        if listings_info.get("ok") and listings_info.get("status") == 200:
            try:
                status, alt = fetch_official_get(self._config, token, "/shop/listings")
            except ClientError:
                alt, status = {}, 0
            if status == 200 and isinstance(alt, dict):
                extra = alt.get("products") or alt.get("listings") or alt.get("items") or []
                if isinstance(extra, list):
                    seen = {item.get("id") for item in products}
                    for item in extra:
                        if isinstance(item, dict) and item.get("id") not in seen:
                            products.append(item)
        return payload, products

    def _discover(self, token: str) -> None:
        assert self._config is not None
        results = dict(self.endpoints)
        official_history = False
        for path in DISCOVERY_PATHS:
            try:
                status, payload = fetch_official_get(self._config, token, path)
            except ClientError as exc:
                results[path] = {"ok": False, "error": str(exc)}
                continue
            keys = sorted(str(k) for k in payload.keys()) if isinstance(payload, dict) else []
            info = {"ok": 200 <= status < 300, "status": status, "keys": keys}
            if isinstance(payload, dict):
                code = payload.get("code") or payload.get("message") or payload.get("error")
                if status >= 400 and code:
                    info["code"] = str(code)[:120]
                # A genuine history endpoint would include a list of past sales.
                for key in ("sales", "trades", "history", "transactions", "sold"):
                    value = payload.get(key)
                    if status == 200 and isinstance(value, list):
                        official_history = True
                        info["history_key"] = key
                        info["history_count"] = len(value)
            results[path] = info
            log.info("商城端點探測 %s → HTTP %s keys=%s", path, status, keys[:12])
        self.endpoints = results
        self.official_history = official_history
        self._discovered = True
        try:
            ENDPOINTS_PATH.write_text(json.dumps({
                "time": now_text(),
                "official_trade_history": official_history,
                "endpoints": results,
            }, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass
