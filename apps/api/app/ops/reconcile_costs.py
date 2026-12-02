"""Compare the usage ledger's estimated cost with the providers' billing exports.

`make reconcile-costs FILES="a.csv b.csv" PERIOD=YYYY-MM` reads billing export files the
operator downloaded (it never calls a billing API and needs no billing credentials),
normalises every row to (day, provider, model, USD cost, tokens where present), sums the
`provider_runs` ledger for the same keys across all workspaces, and prints one row per
key with the ledger cost, the billed cost, the difference, and the difference in percent.

Flags:
- `drift`: the difference is over both 10% of the billed cost and USD 0.50.
- `unpriced`: a billed model has no entry in `model_prices.json`.

The same data is written to `artifacts/reconcile/<period>.json` (gitignored).

Each export is recognised by its header row. Headers are compared case-insensitively
after folding punctuation to `_`, so "Cost ($)" reads as `cost` and "amount.value" as
`amount_value`. A file that matches no known layout fails with the columns each layout
expects. When a vendor renames a column, add the new name to that layout's aliases.

Only providers that have an export in `FILES` are compared; the others are listed as not
reconciled. Billing exports carry no prompt or answer text, and none is printed.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import re
import sys
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from app.core.observability.cost import PRICE_TABLE, PriceTable

DRIFT_PCT = Decimal("10")
DRIFT_USD = Decimal("0.50")
HEADER_SCAN_ROWS = 20
GEMINI_SERVICES = ("generative language", "gemini")
DEFAULT_OUT = Path(__file__).resolve().parents[4] / "artifacts" / "reconcile"
_PERIOD_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_DATE_SUFFIX = re.compile(r"-(\d{4}-\d{2}-\d{2}|\d{8})$")
_GEMINI_WORDS = frozenset({"flash", "lite", "pro", "embedding", "nano", "live", "image", "tts"})
_VERSION = re.compile(r"^\d+(\.\d+)?$")


class ReconcileError(Exception):
    """A problem the operator must fix (bad file, bad period). The message has no secrets."""


def norm_header(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.strip().lstrip("﻿").lower()).strip("_")


def norm_model(model: str) -> str:
    """Compare models by id: lower case, no `models/` prefix, no dated snapshot suffix."""
    value = model.strip().lower().removeprefix("models/")
    return _DATE_SUFFIX.sub("", value)


@dataclass(frozen=True, slots=True)
class BilledRow:
    day: date
    provider: str
    model: str
    cost_usd: Decimal
    token_in: int = 0
    token_out: int = 0
    units: int = 0


@dataclass(frozen=True, slots=True)
class ExportLayout:
    """One billing export layout: the columns it needs, and how to read a row of it."""

    name: str
    provider: str
    required: dict[str, tuple[str, ...]]
    optional: dict[str, tuple[str, ...]]
    reader: Callable[[dict[str, str], dict[str, str], PriceTable], BilledRow | None]

    def match(self, headers: Sequence[str]) -> dict[str, str] | None:
        """Logical field -> column name, or None when a required field is missing."""
        present = {norm_header(h): h for h in headers}
        found: dict[str, str] = {}
        for logical, aliases in {**self.required, **self.optional}.items():
            column = next((present[a] for a in aliases if a in present), None)
            if column is not None:
                found[logical] = column
            elif logical in self.required:
                return None
        return found

    def describe(self) -> str:
        parts = [f"{key} ({' | '.join(aliases)})" for key, aliases in self.required.items()]
        return f"{self.name} [{self.provider}]: " + ", ".join(parts)


# ---------------------------------------------------------------- value parsing


def parse_day(value: str) -> date:
    text = value.strip()
    if not text:
        raise ValueError("empty date")
    if re.fullmatch(r"\d{9,11}(\.\d+)?", text):
        return datetime.fromtimestamp(float(text), tz=UTC).date()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return date.fromisoformat(text)
    if re.fullmatch(r"\d{4}/\d{2}/\d{2}", text):
        return date.fromisoformat(text.replace("/", "-"))
    iso = text.replace("Z", "+00:00").replace(" UTC", "+00:00")
    parsed = datetime.fromisoformat(iso)
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(UTC)
    return parsed.date()


def parse_money(value: str) -> Decimal:
    text = value.strip().replace("$", "").replace(",", "").replace("US", "")
    if text in {"", "-"}:
        return Decimal(0)
    if text.startswith("(") and text.endswith(")"):
        text = "-" + text[1:-1]
    return Decimal(text)


def parse_count(value: str | None) -> int:
    if value is None:
        return 0
    text = value.strip().replace(",", "")
    if not text:
        return 0
    return max(0, int(Decimal(text)))


def _get(row: dict[str, str], cols: dict[str, str], key: str) -> str | None:
    column = cols.get(key)
    return row.get(column) if column else None


def _check_currency(row: dict[str, str], cols: dict[str, str]) -> None:
    currency = (_get(row, cols, "currency") or "").strip().upper()
    if currency and currency != "USD":
        msg = f"currency {currency} is not USD; export the report in USD"
        raise ValueError(msg)


# ---------------------------------------------------------------- layouts


def _read_openai(row: dict[str, str], cols: dict[str, str], _prices: PriceTable) -> BilledRow:
    _check_currency(row, cols)
    line_item = (_get(row, cols, "line_item") or "").strip()
    model = line_item.split(",")[0].strip() or "unknown"
    return BilledRow(
        day=parse_day(_get(row, cols, "day") or ""),
        provider="openai",
        model=norm_model(model),
        cost_usd=parse_money(_get(row, cols, "cost") or ""),
        token_in=parse_count(_get(row, cols, "token_in")),
        token_out=parse_count(_get(row, cols, "token_out")),
    )


def gemini_model_from_sku(sku: str) -> str:
    """'Gemini 2.5 Flash Lite input token count' -> 'gemini-2.5-flash-lite'."""
    words = [w for w in re.split(r"[\s\-_/()]+", sku.lower()) if w]
    if "gemini" not in words:
        return norm_header(sku).replace("_", "-") or "unknown"
    tail: list[str] = []
    for word in words[words.index("gemini") + 1 :]:
        if _VERSION.match(word) or word in _GEMINI_WORDS:
            tail.append(word)
        else:
            break
    return "-".join(["gemini", *tail])


def _read_google(
    row: dict[str, str], cols: dict[str, str], _prices: PriceTable
) -> BilledRow | None:
    service = (_get(row, cols, "service") or "").lower()
    if not any(name in service for name in GEMINI_SERVICES):
        return None
    _check_currency(row, cols)
    sku = _get(row, cols, "sku") or ""
    # Subtotal is after credits and discounts: what is actually paid.
    cost_text = _get(row, cols, "subtotal")
    if cost_text is None or not cost_text.strip():
        cost_text = _get(row, cols, "cost") or ""
    amount = parse_count(_get(row, cols, "usage_amount"))
    unit = (_get(row, cols, "usage_unit") or "").lower()
    is_tokens = "token" in unit or "token" in sku.lower()
    sku_lower = sku.lower()
    token_in = amount if is_tokens and "input" in sku_lower else 0
    token_out = amount if is_tokens and "output" in sku_lower else 0
    return BilledRow(
        day=parse_day(_get(row, cols, "day") or ""),
        provider="gemini",
        model=norm_model(gemini_model_from_sku(sku)),
        cost_usd=parse_money(cost_text),
        token_in=token_in,
        token_out=token_out,
    )


def _read_deepseek(row: dict[str, str], cols: dict[str, str], _prices: PriceTable) -> BilledRow:
    _check_currency(row, cols)
    token_in = (
        parse_count(_get(row, cols, "cache_hit"))
        + parse_count(_get(row, cols, "cache_miss"))
        + parse_count(_get(row, cols, "token_in"))
    )
    return BilledRow(
        day=parse_day(_get(row, cols, "day") or ""),
        provider="deepseek",
        model=norm_model(_get(row, cols, "model") or "unknown"),
        cost_usd=parse_money(_get(row, cols, "cost") or ""),
        token_in=token_in,
        token_out=parse_count(_get(row, cols, "token_out")),
    )


def _tavily_operation(kind: str) -> str:
    kind = kind.strip().lower()
    for name in ("advanced", "extract", "crawl", "map"):
        if name in kind:
            return "search_advanced" if name == "advanced" else name
    return "search_basic"


def _read_tavily(row: dict[str, str], cols: dict[str, str], prices: PriceTable) -> BilledRow:
    _check_currency(row, cols)
    credits = parse_count(_get(row, cols, "credits"))
    model = _tavily_operation(_get(row, cols, "kind") or "")
    cost_text = _get(row, cols, "cost")
    if cost_text is not None and cost_text.strip():
        cost = parse_money(cost_text)
    else:
        # The usage export counts credits only: price them at the file's per-credit rate.
        price = prices.request_price("tavily", model) or prices.request_price(
            "tavily", "search_basic"
        )
        cost = Decimal(credits) * price.usd_per_request if price else Decimal(0)
    requests = parse_count(_get(row, cols, "requests")) or credits
    return BilledRow(
        day=parse_day(_get(row, cols, "day") or ""),
        provider="tavily",
        model=model,
        cost_usd=cost,
        units=requests,
    )


_DAY = ("date", "day", "usage_date", "usage_start_date", "start_date", "start_time_iso",
        "start_time", "usage_start_time", "timestamp", "time")
_CURRENCY = ("currency", "amount_currency", "cost_currency")

LAYOUTS: tuple[ExportLayout, ...] = (
    ExportLayout(
        name="google_cloud_billing_csv",
        provider="gemini",
        required={
            "day": _DAY,
            "service": ("service_description", "service", "service_name"),
            "sku": ("sku_description", "sku", "sku_name"),
            "cost": ("cost", "cost_usd", "cost_before_credits", "unrounded_cost"),
        },
        optional={
            "subtotal": ("subtotal", "subtotal_usd"),
            "usage_amount": ("usage_amount", "usage"),
            "usage_unit": ("usage_unit", "unit"),
            "currency": _CURRENCY,
        },
        reader=_read_google,
    ),
    ExportLayout(
        name="openai_costs_csv",
        provider="openai",
        required={
            "day": _DAY,
            "line_item": ("line_item", "line_item_name"),
            "cost": ("amount_value", "amount", "cost", "cost_usd"),
        },
        optional={
            "currency": _CURRENCY,
            "token_in": ("input_tokens", "n_context_tokens_total"),
            "token_out": ("output_tokens", "n_generated_tokens_total"),
        },
        reader=_read_openai,
    ),
    ExportLayout(
        name="deepseek_usage_csv",
        provider="deepseek",
        required={
            "day": _DAY,
            "model": ("model", "model_name"),
            "cost": ("cost", "amount", "cost_usd", "total_cost", "fee"),
            "cache_hit": ("input_tokens_cache_hit", "cache_hit_tokens",
                          "prompt_cache_hit_tokens", "input_cache_hit_tokens"),
        },
        optional={
            "cache_miss": ("input_tokens_cache_miss", "cache_miss_tokens",
                           "prompt_cache_miss_tokens", "input_cache_miss_tokens"),
            "token_in": ("input_tokens",),
            "token_out": ("output_tokens", "completion_tokens"),
            "currency": _CURRENCY,
        },
        reader=_read_deepseek,
    ),
    ExportLayout(
        name="tavily_usage_csv",
        provider="tavily",
        required={
            "day": _DAY,
            "credits": ("credits", "api_credits", "credits_used", "total_credits"),
        },
        optional={
            "cost": ("cost", "cost_usd", "amount_usd"),
            "requests": ("requests", "request_count", "api_calls"),
            "kind": ("search_depth", "request_type", "endpoint", "type"),
            "currency": _CURRENCY,
        },
        reader=_read_tavily,
    ),
)


def expected_columns_message(path: Path, headers: Sequence[str]) -> str:
    lines = [
        f"{path.name}: billing export not recognised.",
        "Expected one of these layouts (required columns, any listed name):",
        *(f"  - {layout.describe()}" for layout in LAYOUTS),
        f"Found columns: {', '.join(h.strip() for h in headers) or '(none)'}",
    ]
    return "\n".join(lines)


@dataclass(slots=True)
class ParsedExport:
    path: Path
    layout: str
    provider: str
    rows: list[BilledRow]
    skipped_rows: int = 0


def read_export(path: Path, prices: PriceTable = PRICE_TABLE) -> ParsedExport:
    """Detect the layout from the header row and normalise every data row."""
    if not path.is_file():
        raise ReconcileError(f"{path.name}: file not found")
    with path.open(newline="", encoding="utf-8-sig") as handle:
        rows = list(csv.reader(handle))
    first_headers: list[str] = []
    for index, header in enumerate(rows[:HEADER_SCAN_ROWS]):
        if not header or header[0].lstrip().startswith("#"):
            continue  # blank line or a comment line above the header
        if not first_headers:
            first_headers = header
        for layout in LAYOUTS:
            cols = layout.match(header)
            if cols is None:
                continue
            return _read_rows(path, layout, header, cols, rows[index + 1 :], index + 2, prices)
    raise ReconcileError(expected_columns_message(path, first_headers))


def _read_rows(path: Path, layout: ExportLayout, header: list[str], cols: dict[str, str],
               body: list[list[str]], first_line: int, prices: PriceTable) -> ParsedExport:
    parsed = ParsedExport(path=path, layout=layout.name, provider=layout.provider, rows=[])
    for offset, values in enumerate(body):
        if not any(v.strip() for v in values) or values[0].lstrip().startswith("#"):
            continue
        row = dict(zip(header, values, strict=False))
        day_value = (row.get(cols["day"]) or "").strip().lower()
        if day_value in {"total", "totals", "grand total", "subtotal"}:
            parsed.skipped_rows += 1
            continue
        try:
            billed = layout.reader(row, cols, prices)
        except (ValueError, InvalidOperation) as exc:
            reason = str(exc) if "currency" in str(exc) else "unreadable date, number, or cost"
            msg = f"{path.name} line {first_line + offset}: {reason}"
            raise ReconcileError(msg) from None
        if billed is None:
            parsed.skipped_rows += 1
        else:
            parsed.rows.append(billed)
    return parsed


# ---------------------------------------------------------------- ledger


@dataclass(slots=True)
class LedgerTotal:
    cost_usd: Decimal = Decimal(0)
    token_in: int = 0
    token_out: int = 0
    units: int = 0
    rows: int = 0
    unpriced_rows: int = 0


Key = tuple[date, str, str]


def period_bounds(period: str) -> tuple[datetime, datetime]:
    if not _PERIOD_RE.match(period):
        raise ReconcileError(f"PERIOD must be YYYY-MM, got {period!r}")
    year, month = (int(p) for p in period.split("-"))
    start = datetime(year, month, 1, tzinfo=UTC)
    end = datetime(year + (month == 12), month % 12 + 1, 1, tzinfo=UTC)
    return start, end


async def load_ledger(session: Any, period: str) -> dict[Key, LedgerTotal]:
    """Sum `provider_runs` per (UTC day, provider, model) for the period, all workspaces."""
    from sqlalchemy import select

    from app.db.models import ProviderRun

    start, end = period_bounds(period)
    # SQLite stores naive UTC; Postgres compares timestamptz. Naive bounds work for both.
    lower, upper = start.replace(tzinfo=None), end.replace(tzinfo=None)
    if session.get_bind().dialect.name == "postgresql":
        lower, upper = start, end
    stmt = select(
        ProviderRun.created_at,
        ProviderRun.provider,
        ProviderRun.model,
        ProviderRun.cost_estimate_usd,
        ProviderRun.token_in,
        ProviderRun.token_out,
        ProviderRun.token_thinking,
        ProviderRun.unit_count,
        ProviderRun.price_status,
    ).where(
        ProviderRun.created_at >= lower,
        ProviderRun.created_at < upper,
        ProviderRun.provider != "fake",
    )
    totals: dict[Key, LedgerTotal] = defaultdict(LedgerTotal)
    for created, provider, model, cost, tin, tout, thinking, units, status in (
        await session.execute(stmt)
    ).all():
        when = created if created.tzinfo else created.replace(tzinfo=UTC)
        key = (when.astimezone(UTC).date(), provider.strip().lower(), norm_model(model))
        total = totals[key]
        total.rows += 1
        total.token_in += int(tin or 0)
        total.token_out += int(tout or 0) + int(thinking or 0)
        total.units += int(units or 0)
        if cost is None or status == "unpriced":
            total.unpriced_rows += 1
        else:
            total.cost_usd += Decimal(str(cost))
    return dict(totals)


# ---------------------------------------------------------------- comparison


@dataclass(slots=True)
class ReportRow:
    day: date
    provider: str
    model: str
    ledger_usd: Decimal
    billed_usd: Decimal
    billed_tokens_in: int
    billed_tokens_out: int
    ledger_tokens_in: int
    ledger_tokens_out: int
    ledger_unpriced_rows: int
    flags: list[str] = field(default_factory=list)

    @property
    def diff_usd(self) -> Decimal:
        """Ledger minus billed: positive means the ledger estimated high."""
        return self.ledger_usd - self.billed_usd

    @property
    def diff_pct(self) -> Decimal | None:
        if self.billed_usd == 0:
            return Decimal(0) if self.ledger_usd == 0 else None
        return self.diff_usd / abs(self.billed_usd) * 100


@dataclass(slots=True)
class Report:
    period: str
    files: list[dict[str, Any]]
    rows: list[ReportRow]
    providers_reconciled: list[str]
    providers_not_reconciled: dict[str, str]

    @property
    def flagged(self) -> list[ReportRow]:
        return [row for row in self.rows if row.flags]


def is_priced(prices: PriceTable, provider: str, model: str) -> bool:
    if provider == "tavily":
        return prices.request_price(provider, model) is not None
    return any(
        entry.provider == provider and norm_model(entry.model) == model
        for entry in prices.token_models
    )


def compare(
    period: str,
    exports: Sequence[ParsedExport],
    ledger: dict[Key, LedgerTotal],
    prices: PriceTable = PRICE_TABLE,
) -> Report:
    start, end = period_bounds(period)
    billed: dict[Key, list[BilledRow]] = defaultdict(list)
    for export in exports:
        for row in export.rows:
            if start.date() <= row.day < end.date():
                billed[(row.day, row.provider, row.model)].append(row)
    covered = sorted({export.provider for export in exports})
    rows: list[ReportRow] = []
    for key in sorted(set(billed) | {k for k in ledger if k[1] in covered}):
        day, provider, model = key
        items = billed.get(key, [])
        total = ledger.get(key, LedgerTotal())
        row = ReportRow(
            day=day,
            provider=provider,
            model=model,
            ledger_usd=total.cost_usd,
            billed_usd=sum((item.cost_usd for item in items), Decimal(0)),
            billed_tokens_in=sum(item.token_in for item in items),
            billed_tokens_out=sum(item.token_out for item in items),
            ledger_tokens_in=total.token_in,
            ledger_tokens_out=total.token_out,
            ledger_unpriced_rows=total.unpriced_rows,
        )
        pct = row.diff_pct
        if abs(row.diff_usd) > DRIFT_USD and (pct is None or abs(pct) > DRIFT_PCT):
            row.flags.append("drift")
        if items and not is_priced(prices, provider, model):
            row.flags.append("unpriced")
        rows.append(row)
    ledger_only = sorted({k[1] for k in ledger} - set(covered))
    return Report(
        period=period,
        files=[
            {"file": e.path.name, "layout": e.layout, "provider": e.provider,
             "rows": len(e.rows), "skipped_rows": e.skipped_rows}
            for e in exports
        ],
        rows=rows,
        providers_reconciled=covered,
        providers_not_reconciled={p: "no billing export given" for p in ledger_only},
    )


# ---------------------------------------------------------------- output


def _usd(value: Decimal) -> str:
    return f"{value:.4f}"


def _pct(value: Decimal | None) -> str:
    return "n/a" if value is None else f"{value:+.1f}%"


def render_table(report: Report) -> str:
    header = ("day", "provider", "model", "ledger_usd", "billed_usd", "diff_usd", "diff_pct",
              "flags")
    body = [
        (str(r.day), r.provider, r.model, _usd(r.ledger_usd), _usd(r.billed_usd),
         f"{r.diff_usd:+.4f}", _pct(r.diff_pct), ",".join(r.flags) or "-")
        for r in report.rows
    ]
    by_provider: dict[str, list[ReportRow]] = defaultdict(list)
    for r in report.rows:
        by_provider[r.provider].append(r)
    for provider in sorted(by_provider):
        group = by_provider[provider]
        ledger = sum((r.ledger_usd for r in group), Decimal(0))
        billed = sum((r.billed_usd for r in group), Decimal(0))
        diff = ledger - billed
        pct = (diff / abs(billed) * 100) if billed else (Decimal(0) if not ledger else None)
        body.append(("TOTAL", provider, "*", _usd(ledger), _usd(billed), f"{diff:+.4f}",
                     _pct(pct), "-"))
    widths = [max(len(str(c)) for c in col) for col in zip(header, *body, strict=False)]
    lines = [f"Cost reconciliation {report.period} (ledger is an estimate from list prices)"]
    for entry in report.files:
        lines.append(f"  file {entry['file']}: {entry['layout']}, {entry['rows']} rows"
                     f" ({entry['skipped_rows']} skipped)")
    lines.append("  ".join(h.ljust(w) for h, w in zip(header, widths, strict=True)))
    for values in body:
        lines.append("  ".join(str(v).ljust(w) for v, w in zip(values, widths, strict=True)))
    drift = [r for r in report.rows if "drift" in r.flags]
    unpriced = sorted({(r.provider, r.model) for r in report.rows if "unpriced" in r.flags})
    lines.append(
        f"drift rows (>{DRIFT_PCT}% and >${DRIFT_USD}): {len(drift)}"
        + (" — " + "; ".join(f"{r.day} {r.provider}/{r.model}" for r in drift) if drift else "")
    )
    lines.append(
        f"billed models missing from the price file: {len(unpriced)}"
        + (" — " + ", ".join(f"{p}/{m}" for p, m in unpriced) if unpriced else "")
    )
    for provider, reason in report.providers_not_reconciled.items():
        lines.append(f"not reconciled: {provider} ({reason})")
    return "\n".join(lines)


def report_json(report: Report) -> dict[str, Any]:
    def money(value: Decimal | None) -> float | None:
        return None if value is None else float(round(value, 6))

    return {
        "period": report.period,
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "drift_rule": {"pct_over": float(DRIFT_PCT), "usd_over": float(DRIFT_USD)},
        "files": report.files,
        "providers_reconciled": report.providers_reconciled,
        "providers_not_reconciled": report.providers_not_reconciled,
        "rows": [
            {
                "day": str(r.day),
                "provider": r.provider,
                "model": r.model,
                "ledger_usd": money(r.ledger_usd),
                "billed_usd": money(r.billed_usd),
                "diff_usd": money(r.diff_usd),
                "diff_pct": money(r.diff_pct),
                "billed_tokens_in": r.billed_tokens_in,
                "billed_tokens_out": r.billed_tokens_out,
                "ledger_tokens_in": r.ledger_tokens_in,
                "ledger_tokens_out": r.ledger_tokens_out,
                "ledger_unpriced_rows": r.ledger_unpriced_rows,
                "flags": r.flags,
            }
            for r in report.rows
        ],
    }


def write_report(report: Report, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{report.period}.json"
    path.write_text(json.dumps(report_json(report), indent=2) + "\n", encoding="utf-8")
    return path


# ---------------------------------------------------------------- entry points


def split_files(values: Iterable[str]) -> list[Path]:
    paths: list[Path] = []
    for value in values:
        paths.extend(Path(part) for part in value.split() if part)
    return paths


async def run(
    files: Sequence[Path],
    period: str,
    session_factory: Any,
    *,
    out_dir: Path = DEFAULT_OUT,
    prices: PriceTable = PRICE_TABLE,
    out: Any = None,
) -> Report:
    """Parse the exports, sum the ledger, print the table, and write the JSON report."""
    stream = out or sys.stdout
    period_bounds(period)
    if not files:
        raise ReconcileError('FILES is empty: pass FILES="path/to/export.csv ..."')
    exports = [read_export(path, prices) for path in files]
    async with session_factory() as session:
        ledger = await load_ledger(session, period)
    report = compare(period, exports, ledger, prices)
    print(render_table(report), file=stream)
    path = write_report(report, out_dir)
    print(f"wrote {path}", file=stream)
    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="reconcile-costs",
        description="Compare the usage ledger with downloaded billing exports (offline).",
    )
    parser.add_argument("--period", required=True, help="Month to compare, YYYY-MM")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="Report directory")
    parser.add_argument("files", nargs="*", help="Billing export CSV files")
    return parser


async def _main_async(args: argparse.Namespace) -> int:
    from app.core.settings import get_settings
    from app.db.session import create_engine, create_session_factory

    settings = get_settings()
    if not settings.database_url:
        raise ReconcileError("DATABASE_URL is not set")
    engine = create_engine(settings)
    try:
        await run(
            split_files(args.files),
            args.period,
            create_session_factory(engine),
            out_dir=args.out,
        )
    finally:
        await engine.dispose()
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return asyncio.run(_main_async(args))
    except ReconcileError as exc:
        print(f"reconcile-costs: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 — never echo a connection string or key
        print(f"reconcile-costs: failed ({type(exc).__name__}){schema_hint(exc)}", file=sys.stderr)
        return 1


def schema_hint(exc: BaseException) -> str:
    """A fixed hint when the ledger table predates the session 10 migration. No SQL text."""
    if "UndefinedColumn" in repr(exc) or "does not exist" in str(exc):
        return (
            " — provider_runs is missing ledger columns: this database is behind the latest "
            "migration. Run `make migrate` against it (a dev branch), then rerun."
        )
    return ""


if __name__ == "__main__":
    raise SystemExit(main())
