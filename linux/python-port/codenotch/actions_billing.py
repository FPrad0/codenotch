"""GitHub Actions spend, read from the billing usage report CSV the user downloads from GitHub.

Read-only by design: no token, no API, nothing that could start or manage a workflow. An import
replaces the saved summary as a whole, so importing the same file again cannot double anything, and
a file that fails to parse never touches the summary already saved.

Money is Decimal end to end and stored as strings. Quantities are kept per unit (minutes, GB-hours,
...) and never added across units; amounts in different currencies are refused rather than summed.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from . import config
from .models import LimitWindow, UsageSnapshot

STORE = "actions-billing.json"
QUOTA_KEY = "actions_minutes_quota"
# Re-reading the local summary is cheap, and keeps the reading fresh for the notch's staleness rule
poll_secs = 300
MAX_BYTES = 50 * 1024 * 1024
NO_REPO = ""

# The usage report's own column names, plus the spellings older exports and spreadsheet
# re-saves use. Matched case- and space-insensitively.
ALIASES = {
    "date": ("date", "usage_at", "usage_date"),
    "product": ("product",),
    "sku": ("sku",),
    "quantity": ("quantity",),
    "unit": ("unit_type",),
    "gross": ("gross_amount",),
    "discount": ("discount_amount",),
    "net": ("net_amount",),
    "repository": ("repository", "repository_name"),
    "currency": ("currency",),
}


class BillingError(Exception):
    """A message safe to show and to log: it never carries a cell's content."""


def _header_map(header: list[str]) -> dict[str, int]:
    norm = ["_".join(h.strip().lower().replace("-", " ").split()) for h in header]
    return {key: norm.index(name) for key, names in ALIASES.items()
            for name in reversed(names) if name in norm}


def _decimal(raw: str, line: int, col: str) -> Decimal:
    s = raw.strip().replace(",", "").replace("$", "")
    try:
        v = Decimal(s)
    except InvalidOperation:
        raise BillingError(f"valor inválido na linha {line} (coluna {col})") from None
    if not v.is_finite():
        raise BillingError(f"valor inválido na linha {line} (coluna {col})")
    return v


def money(v: Decimal | None) -> str | None:
    """Cents when that is exact, otherwise every digit the report gave: rounding a fraction of a
    cent down to 0.00 would claim nothing was charged."""
    if v is None:
        return None
    cents = v.quantize(Decimal("0.01"))
    if cents == v:
        return f"{cents:.2f}"
    return format(v.normalize(), "f")


def qty(v: Decimal) -> str:
    return format(v.normalize(), "f") if v != 0 else "0"


def parse(text: str) -> dict:
    if not text.strip():
        raise BillingError("arquivo vazio")
    try:
        rows = list(csv.reader(io.StringIO(text)))
    except csv.Error:
        raise BillingError("o arquivo não é um CSV válido") from None
    rows = [r for r in rows if any(c.strip() for c in r)]
    if not rows:
        raise BillingError("arquivo vazio")
    cols = _header_map(rows[0])
    missing = [k for k in ("date", "product", "quantity", "unit") if k not in cols]
    if missing or ("net" not in cols and "gross" not in cols):
        raise BillingError("não parece o relatório de uso do GitHub (colunas obrigatórias ausentes)")
    has_gross, has_discount, has_net = "gross" in cols, "discount" in cols, "net" in cols

    def cell(r, key):
        i = cols.get(key)
        return r[i].strip() if i is not None and i < len(r) else ""

    groups: dict[tuple, dict] = {}
    days: list[date] = []
    currencies: set[str] = set()
    ignored = 0
    for n, r in enumerate(rows[1:], start=2):
        if cell(r, "product").lower() != "actions":
            ignored += 1
            continue
        try:
            days.append(date.fromisoformat(cell(r, "date")[:10]))
        except ValueError:
            raise BillingError(f"data inválida na linha {n}") from None
        unit = cell(r, "unit").lower()
        if not unit:
            raise BillingError(f"unidade ausente na linha {n}")
        currencies.add(cell(r, "currency").upper() or "USD")
        key = (cell(r, "repository") or NO_REPO, cell(r, "sku").lower() or unit, unit)
        g = groups.setdefault(key, {"quantity": Decimal(0), "gross": Decimal(0),
                                    "discount": Decimal(0), "net": Decimal(0)})
        g["quantity"] += _decimal(cell(r, "quantity"), n, "quantity")
        for k, present in (("gross", has_gross), ("discount", has_discount), ("net", has_net)):
            if present:
                g[k] += _decimal(cell(r, k), n, k)
        if not has_net:  # gross alone is list price, not a charge: net only when a discount says so
            g["net"] = g["gross"] - g["discount"] if has_discount else None

    if not groups:
        raise BillingError("nenhuma linha de GitHub Actions no arquivo")
    if len(currencies) > 1:
        raise BillingError("o arquivo mistura moedas; os valores não podem ser somados")

    def total(k):
        vals = [g[k] for g in groups.values()]
        return None if any(v is None for v in vals) else sum(vals, Decimal(0))

    net_known = has_net or has_discount
    units: dict[str, Decimal] = {}
    repos: dict[str, Decimal] = {}
    for (repo, _sku, unit), g in groups.items():
        units[unit] = units.get(unit, Decimal(0)) + g["quantity"]
        if net_known:
            repos[repo] = repos.get(repo, Decimal(0)) + g["net"]
    return {
        "currency": currencies.pop(),
        "period": {"start": min(days).isoformat(), "end": max(days).isoformat()},
        "has_gross": has_gross,
        "has_discount": has_discount,
        "quota": None,  # the usage report carries no quota; 0 charged is not "quota left"
        "net": money(total("net")) if net_known else None,
        "gross": money(total("gross")) if has_gross else None,
        "discount": money(total("discount")) if has_discount else None,
        "quantities": [{"unit": u, "quantity": qty(v)} for u, v in sorted(units.items())],
        "repositories": [{"repository": r, "net": money(v)}
                         for r, v in sorted(repos.items(), key=lambda kv: (-kv[1], kv[0]))],
        "usage": [{"repository": repo, "sku": sku, "unit": unit, "quantity": qty(g["quantity"]),
                   "gross": money(g["gross"]) if has_gross else None,
                   "discount": money(g["discount"]) if has_discount else None,
                   "net": money(g["net"]) if net_known else None}
                  for (repo, sku, unit), g in sorted(groups.items())],
        "actions_rows": len(days),
        "ignored_rows": ignored,
    }


def import_file(path: str | os.PathLike, now_ms: int) -> dict:
    p = Path(path)
    try:
        if p.stat().st_size > MAX_BYTES:
            raise BillingError("arquivo grande demais para um relatório de uso")
        raw = p.read_bytes()
    except OSError:
        raise BillingError("não foi possível ler o arquivo") from None
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise BillingError("o arquivo não está em UTF-8") from None
    summary = parse(text)
    summary["file"] = p.name
    summary["sha256"] = hashlib.sha256(raw).hexdigest()
    summary["imported_at"] = now_ms
    return summary


def load(directory: Path | None = None) -> dict | None:
    try:
        data = json.loads(((directory or config.config_dir()) / STORE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def save(summary: dict, directory: Path | None = None) -> None:
    target = (directory or config.config_dir()) / STORE
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, target)


# ---- the notch: the saved summary as a provider reading ----

def _quota() -> Decimal | None:
    """The monthly included minutes the user typed in Settings: the report itself never says."""
    try:
        v = json.loads(config.config_path().read_text(encoding="utf-8")).get(QUOTA_KEY)
    except (OSError, ValueError, AttributeError):
        return None
    return Decimal(v) if isinstance(v, int) and not isinstance(v, bool) and v > 0 else None


def present() -> bool:
    return load() is not None


def snapshot(summary: dict | None, quota: Decimal | None, now_ms: int) -> UsageSnapshot:
    if not summary:
        return UsageSnapshot(status="absent")
    minutes = sum((Decimal(q["quantity"]) for q in summary.get("quantities", []) if q.get("unit") == "minutes"),
                  Decimal(0))
    cur = "US$" if summary.get("currency") == "USD" else summary.get("currency", "")
    net = summary.get("net")
    period = summary.get("period") or {}
    parts = [f"Net spend {cur} {net}" if net is not None else "Net spend not reported",
             f"{period.get('start', '?')} → {period.get('end', '?')}"]
    windows = []
    if quota:
        # derived: our division against a number the user typed, not GitHub's own meter. Minutes are
        # the report's quantities; plan multipliers (Windows, macOS) are not applied.
        windows.append(LimitWindow(id="minutes", label="Minutes in the report",
                                   used=float(minutes / quota), derived=True))
    else:
        parts.append("quota not reported — set it in Settings → GitHub Actions")
    return UsageSnapshot(status="ok", windows=windows, fetched_at=now_ms, note=" · ".join(parts))


def read_once(_prev: UsageSnapshot) -> UsageSnapshot:
    return snapshot(load(), _quota(), config.now_ms())
