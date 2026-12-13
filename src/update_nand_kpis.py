#!/usr/bin/env python3
"""Update the NAND KPI evidence ledger from official IR documents."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import subprocess
import tempfile
import time
import urllib.request
from datetime import date, datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urljoin, urlparse

ROOT = Path(__file__).parents[1]
SOURCE = ROOT / "data/financial_db/nand_kpi_sources.json"
LEDGER = ROOT / "data/financial_db/nand_kpi_observations.json"
STATE = ROOT / "data/financial_db/nand_kpi_collection_state.json"
UA = os.getenv("NAND_KPI_USER_AGENT") or "KAFKA2306 NAND KPI collector"
SEC_UA = os.getenv("SEC_USER_AGENT") or "KAFKA2306 semiconductor-earnings-model (contact@kafka2306.dev)"
PARSER_VERSION = "2026-12-13.v2"
MONTHS = {
    name.lower(): index
    for index, full in enumerate(
        "January February March April May June July August September October November December".split(),
        1,
    )
    for name in (full, full[:3])
}
PAGE_LIMIT = 20
DOCUMENT_LIMIT = 40


_DATE_PATTERNS = (
    re.compile(r"(?P<year>20\d{2})[-_/](?P<month>0?[1-9]|1[0-2])[-_/](?P<day>0?[1-9]|[12]\d|3[01])"),
    re.compile(r"(?<!\d)(?P<year>20\d{2})(?P<month>0[1-9]|1[0-2])(?P<day>0[1-9]|[12]\d|3[01])(?!\d)"),
)


def content_sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _parse_seen_date(value: Any) -> date | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def date_from_url(url: str) -> date | None:
    for pattern in _DATE_PATTERNS:
        match = pattern.search(url)
        if not match:
            continue
        try:
            return date(
                int(match.group("year")),
                int(match.group("month")),
                int(match.group("day")),
            )
        except ValueError:
            continue
    return None


def candidate_date(candidate: dict[str, Any]) -> date | None:
    return (
        _parse_seen_date(candidate.get("period_end"))
        or _parse_seen_date(candidate.get("as_of"))
        or date_from_url(str(candidate.get("source_url") or ""))
    )


def previous_document_map(previous_source_state: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    if not isinstance(previous_source_state, dict):
        return {}
    documents = previous_source_state.get("documents", [])
    if not isinstance(documents, list):
        return {}
    return {
        str(item.get("source_url")): dict(item)
        for item in documents
        if isinstance(item, dict) and item.get("source_url")
    }


def _discovery_rank(candidate: dict[str, Any]) -> int:
    value = candidate.get("discovery_rank")
    return value if isinstance(value, int) and value >= 0 else 10**9


def _prefer_candidate(
    candidate: dict[str, Any],
    existing: dict[str, Any],
) -> bool:
    candidate_observed = candidate_date(candidate)
    existing_observed = candidate_date(existing)
    if candidate_observed is not None and existing_observed is None:
        return True
    if candidate_observed is None and existing_observed is not None:
        return False
    if candidate_observed is not None and existing_observed is not None:
        if candidate_observed != existing_observed:
            return candidate_observed > existing_observed
    return _discovery_rank(candidate) < _discovery_rank(existing)


def prioritize_candidates(
    candidates: Iterable[dict[str, Any]],
    previous_documents: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return unique candidates with unprocessed and recent documents first.

    Ordering never depends on dictionary insertion order or URL lexical order.
    A document absent from the persisted collection state is always considered
    before a previously checked document. Within each group, explicit reporting
    dates and dates embedded in URLs are sorted newest first. If dates are not
    available, the source page's discovery order is used.
    """
    unique: dict[str, dict[str, Any]] = {}
    for raw in candidates:
        url = str(raw.get("source_url") or "")
        if not url:
            continue
        candidate = dict(raw)
        candidate["source_url"] = url
        existing = unique.get(url)
        if existing is None or _prefer_candidate(candidate, existing):
            unique[url] = candidate

    def key(candidate: dict[str, Any]) -> tuple[int, int, int, str]:
        url = candidate["source_url"]
        previous = previous_documents.get(url)
        processed = bool(
            previous
            and previous.get("parse_status") in {"parsed", "no_kpi", "unchanged"}
            and previous.get("parser_version") == PARSER_VERSION
        )
        observed_date = candidate_date(candidate)
        ordinal = observed_date.toordinal() if observed_date else 0
        return (
            1 if processed else 0,
            -ordinal,
            _discovery_rank(candidate),
            url,
        )

    return sorted(unique.values(), key=key)


def select_candidates(
    candidates: Iterable[dict[str, Any]],
    previous_documents: dict[str, dict[str, Any]],
    *,
    limit: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if limit < 1:
        raise ValueError("candidate limit must be positive")
    ordered = prioritize_candidates(candidates, previous_documents)
    selected = ordered[:limit]
    skipped = [
        {
            "source_url": item["source_url"],
            "reason": "candidate_limit",
            "candidate_date": (
                candidate_date(item).isoformat() if candidate_date(item) else None
            ),
            "previously_processed": item["source_url"] in previous_documents,
        }
        for item in ordered[limit:]
    ]
    return selected, skipped


def should_parse_document(
    previous: dict[str, Any] | None,
    current_content_sha256: str,
) -> bool:
    if not previous:
        return True
    if previous.get("parser_version") != PARSER_VERSION:
        return True
    if previous.get("content_sha256") != current_content_sha256:
        return True
    return previous.get("parse_status") not in {"parsed", "no_kpi", "unchanged"}


def build_document_state(
    *,
    candidate: dict[str, Any],
    previous: dict[str, Any] | None,
    checked_at: str,
    content_hash: str | None,
    parse_status: str,
    observation_count: int = 0,
    error: Exception | None = None,
) -> dict[str, Any]:
    discovered_at = (
        previous.get("first_discovered_at")
        if previous and previous.get("first_discovered_at")
        else checked_at
    )
    result = {
        "source_url": candidate["source_url"],
        "first_discovered_at": discovered_at,
        "last_checked_at": checked_at,
        "content_sha256": content_hash,
        "parse_status": parse_status,
        "parser_version": PARSER_VERSION,
        "period_end": candidate.get("period_end"),
        "as_of": candidate.get("as_of"),
        "observation_count": observation_count,
        "retry_count": int(previous.get("retry_count", 0)) if previous else 0,
    }
    if error is not None:
        result["retry_count"] += 1
        result["error_type"] = type(error).__name__
        result["error_message"] = str(error)[:300]
    return result


BAND_POLICY_ID = "qualitative-percentage-band.v1"


def _clean(text: str) -> str:
    return (
        re.sub(
            r"\s+",
            " ",
            text.replace("–", "-").replace("—", "-").replace("％", "%").replace("\u00a0", " "),
        )
        .strip()
        .lower()
    )


def percentage_interval(phrase: str, *, direction: str = "increase") -> tuple[float, float]:
    """Map a disclosed qualitative percentage phrase to an auditable ratio interval."""
    text = _clean(phrase)
    if text in {"flat", "unchanged"}:
        return (0.0, 0.0)
    sign = -1.0 if direction in {"decline", "decrease", "down"} else 1.0
    exact = re.search(r"(?:(almost|approximately|about|around)\s*)?(\d+(?:\.\d+)?)\s*%", text)
    decade = re.search(r"\b(low|mid|high)(?:-to-(low|mid|high))?[- ]?(?:(\d{2})s\b|(\d{1,2})\s*%(?:\s*range\b)?)", text)
    if decade and decade.group(3) is not None or (decade and decade.group(4) is not None):
        offsets = {"low": (1, 3), "mid": (4, 6), "high": (7, 9)}
        base = int(decade.group(3) or decade.group(4))
        low = (base + offsets[decade.group(1)][0]) / 100.0
        high = (base + offsets[decade.group(2) or decade.group(1)][1]) / 100.0
        return (-high, -low) if sign < 0 else (low, high)
    if exact:
        qualifier = exact.group(1) or ""
        value = float(exact.group(2)) / 100.0
        if qualifier == "almost":
            low, high = round(max(value - 0.01, 0.0), 6), round(value, 6)
        else:
            spread = 0.005 if qualifier in {"approximately", "about", "around"} else 0.0
            low, high = max(value - spread, 0.0), value + spread
        return (round(-high, 6), round(-low, 6)) if sign < 0 else (round(low, 6), round(high, 6))
    teens = re.search(r"\b(low|mid|high)(?:-to-(low|mid|high))?[- ]?teens\b", text)
    if teens:
        offsets = {"low": (11, 13), "mid": (14, 16), "high": (17, 19)}
        low = offsets[teens.group(1)][0] / 100.0
        high = offsets[teens.group(2) or teens.group(1)][1] / 100.0
        return (-high, -low) if sign < 0 else (low, high)
    single = re.search(r"\b(low|mid|high)(?:-to-(low|mid|high))?[- ]?single[- ]digit", text)
    if single:
        offsets = {"low": (1, 3), "mid": (4, 6), "high": (7, 9)}
        low = offsets[single.group(1)][0] / 100.0
        high = offsets[single.group(2) or single.group(1)][1] / 100.0
        return (-high, -low) if sign < 0 else (low, high)
    double = re.search(r"\b(low|mid|high)(?:-to-(low|mid|high))?[- ]?double[- ]digit", text)
    if double:
        offsets = {"low": (10, 13), "mid": (14, 16), "high": (17, 19)}
        low = offsets[double.group(1)][0] / 100.0
        high = offsets[double.group(2) or double.group(1)][1] / 100.0
        return (-high, -low) if sign < 0 else (low, high)
    raise ValueError(f"Unsupported qualitative percentage phrase: {phrase!r}")


def extract_micron_nand_kpis(text: str) -> dict[str, Any]:
    """Parse the Micron NAND results section, not nearby DRAM or outlook text.

    Official prepared remarks vary between qualitative bands and exact percentages.
    A section must contain both shipment and price changes; otherwise fail closed.
    """
    normalized = re.sub(r"\s+", " ", text.replace("–", "-").replace("—", "-"))
    normalized = re.sub(r"(?i)\b(low|mid|high)-\s*to-", r"\1-to-", normalized)
    anchor = re.search(
        r"\bNAND\b\s+Fiscal\s+Q[1-4]\s+NAND\s+revenue\b",
        normalized,
        flags=re.IGNORECASE,
    )
    if not anchor:
        raise ValueError("Micron NAND KPI paragraph not found")

    section = normalized[anchor.end():anchor.end() + 1050]
    shipments = re.search(
        r"\b(?:NAND\s+)?bit shipments\s+"
        r"(?P<direction>increased|were up|declined|decreased|were down)\b",
        section[:650],
        flags=re.IGNORECASE,
    )
    if not shipments:
        raise ValueError("Micron NAND shipment change not found")
    price = re.search(
        r"\bprices\s+(?P<direction>increased|were up|declined|decreased|were down)\b",
        section[shipments.end():shipments.end() + 330],
        flags=re.IGNORECASE,
    )
    if not price:
        raise ValueError("Micron NAND price change not found")

    price_start = shipments.end() + price.start()
    phrase_pattern = (
        r"(?i)\b(?:(?:low|mid|high)(?:-to-(?:low|mid|high))?[- ]?"
        r"(?:single[- ]digit|double[- ]digit|teens|\d{2}s)|"
        r"(?:approximately|about|around)\s*\d+(?:\.\d+)?\s*%|"
        r"\d+(?:\.\d+)?\s*%)"
    )

    def parse(statement: str) -> dict[str, Any]:
        direction = (
            "decline"
            if re.search(r"\b(?:declined|decreased|were down)\b", statement, re.I)
            else "increase"
        )
        match = re.search(phrase_pattern, statement)
        if not match:
            raise ValueError(f"No supported percentage phrase in {statement!r}")
        phrase = match.group(0)
        low, high = percentage_interval(phrase, direction=direction)
        return {
            "value_low": low,
            "value_high": high,
            "reported_text": statement[:match.end()].strip(),
            "reported_phrase": phrase,
        }

    return {
        "bit_shipments": parse(section[shipments.start():price_start]),
        "asp": parse(section[price_start:price_start + 190]),
    }


class Links(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.items: list[tuple[str, str]] = []
        self.href: str | None = None
        self.text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "a":
            self.href = dict(attrs).get("href")
            self.text = []

    def handle_data(self, data: str) -> None:
        if self.href is not None:
            self.text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self.href is not None:
            self.items.append((self.href, " ".join(self.text).strip()))
            self.href = None
            self.text = []


def load(path: Path, default: Any | None = None) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def fetch(url: str) -> tuple[bytes, str]:
    host = (urlparse(url).hostname or "").lower()
    agent = SEC_UA if host.endswith(".sec.gov") else UA
    if host.endswith(".sec.gov"):
        time.sleep(0.2)
    request = urllib.request.Request(
        url,
        headers={"User-Agent": agent, "Accept": "text/html,application/pdf,application/json,*/*"},
    )
    with urllib.request.urlopen(request, timeout=45) as response:
        return response.read(), response.headers.get_content_type()


def allowed(url: str, domains: list[str]) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == domain or host.endswith("." + domain) for domain in domains)


def links(url: str, body: bytes, domains: list[str]) -> list[dict[str, Any]]:
    parser = Links()
    parser.feed(body.decode("utf-8", errors="replace"))
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for discovery_rank, (href, text) in enumerate(parser.items):
        absolute = urljoin(url, href)
        label = f"{text} {absolute}".lower()
        if absolute in seen or not allowed(absolute, domains):
            continue
        if not any(
            word in label
            for word in (
                "earnings",
                "financial",
                "result",
                "presentation",
                "prepared",
                "remarks",
                "script",
                "quarter",
            )
        ):
            continue
        seen.add(absolute)
        result.append(
            {
                "url": absolute,
                "text": text,
                "discovery_rank": discovery_rank,
            }
        )
    return result


def pdf_text(content: bytes) -> str:
    with tempfile.TemporaryDirectory() as directory:
        pdf = Path(directory) / "document.pdf"
        text = Path(directory) / "document.txt"
        pdf.write_bytes(content)
        try:
            subprocess.run(
                ["pdftotext", "-layout", str(pdf), str(text)],
                check=True,
                capture_output=True,
                text=True,
            )
            return text.read_text(encoding="utf-8", errors="replace")
        except (FileNotFoundError, subprocess.CalledProcessError) as exc:
            try:
                import pypdf
            except ImportError as import_exc:
                raise RuntimeError("pdftotext (poppler-utils) or pypdf is required") from (exc or import_exc)
            reader = pypdf.PdfReader(io.BytesIO(content))
            if reader.is_encrypted:
                reader.decrypt("")
            return "\n".join((page.extract_text() or "") for page in reader.pages)


def parse_date(value: str) -> str:
    match = re.fullmatch(r"([A-Za-z]+)\s+(\d{1,2}),\s+(\d{4})", value.strip())
    if not match or match.group(1).lower() not in MONTHS:
        raise ValueError(value)
    return date(
        int(match.group(3)),
        MONTHS[match.group(1).lower()],
        int(match.group(2)),
    ).isoformat()


def infer(text: str, fallback: dict[str, Any]) -> dict[str, Any] | None:
    result = dict(fallback)
    flat = re.sub(r"\s+", " ", text)
    if not result.get("period_end"):
        match = re.search(
            r"(?i)(?:quarter|three months|period)\s+ended\s+([A-Z][a-z]+\s+\d{1,2},\s+\d{4})",
            flat,
        )
        if match:
            result["period_end"] = parse_date(match.group(1))
    match = re.search(r"(?i)(?:fiscal\s+)?Q([1-4])\s*(?:FY)?\s*(20\d{2})", flat)
    if match:
        result.setdefault("fiscal_period", "Q" + match.group(1))
        result.setdefault("fiscal_year", int(match.group(2)))
    if not result.get("as_of"):
        dates = re.findall(r"([A-Z][a-z]+\s+\d{1,2},\s+20\d{2})", flat[:4000])
        if dates:
            result["as_of"] = parse_date(dates[0])
    if not result.get("period_end"):
        return None
    result.setdefault("as_of", result["period_end"])
    result.setdefault("document_type", "earnings_presentation")
    return result


def extract_kioxia_nand_kpis(text: str) -> dict[str, dict[str, Any]] | None:
    """Parse Kioxia financial presentation Bit Growth (QoQ) and ASP (QoQ) slides."""
    flat = re.sub(
        r"\s+",
        " ",
        text.replace("–", "-").replace("—", "-").replace("％", "%").replace("（", "(").replace("）", ")"),
    )
    flat = re.sub(r"(?i)\b(low|mid|high)-\s*to-", r"\1-to-", flat)
    phrase_pattern = (
        r"(?i)\b(?:flat|(?:(?:low|mid|high)(?:-to-(?:low|mid|high))?[- ]?"
        r"(?:single[- ]digit|double[- ]digit|teens|\d{2}s|\d{1,2}\s*%\s*(?:range)?)|"
        r"(?:almost|approximately|about|around)\s*\d+(?:\.\d+)?\s*%|\d+(?:\.\d+)?\s*%)"
        r"(?:\s*%?\s*(?:increase|decrease|decline))?)"
    )

    def parse_kpi(label_pattern: str) -> dict[str, Any] | None:
        m = re.search(label_pattern + r"\s*(.{1,100})", flat, re.I)
        if not m:
            return None
        snippet = m.group(1)
        # Keep only up to the next metric/footnote boundary
        snippet = re.split(r"(?i)(?:\bASP\d*\s*\(QoQ\)|\bMargin\b|\bEarnings\s+Per\s+Share|\bCame\s+in\b|\bLike-for-Like\b)", snippet)[0].strip()
        if re.search(r"(?i)\bmore than doubled\b", snippet):
            return None
        hit = re.search(phrase_pattern, snippet)
        if not hit:
            return None
        phrase = hit.group(0).strip()
        direction = "decline" if re.search(r"(?i)\b(?:decrease|decline|down)\b", snippet) else "increase"
        if _clean(phrase) != "flat" and not re.search(r"(?i)\b(?:increase|decrease|decline)\b", snippet):
            return None
        clean_phrase = re.sub(r"(?i)\s+(?:increase|decrease|decline)\s*$", "", phrase).strip()
        low, high = percentage_interval(clean_phrase, direction=direction)
        return {
            "value_low": low,
            "value_high": high,
            "reported_text": m.group(0).split("Like-for-Like")[0].strip()[:220],
            "reported_phrase": f"{clean_phrase} {direction}".strip() if clean_phrase.lower() != "flat" else "Flat",
        }

    bits = parse_kpi(r"\bBit\s+Growth\d*\s*\(\s*QoQ\s*\)")
    asp = parse_kpi(r"\bASP\d*\s*\(\s*QoQ\s*\)")
    result: dict[str, dict[str, Any]] = {}
    if bits:
        result["bit_shipments"] = bits
    if asp:
        result["asp"] = asp
    return result or None


def extract_sandisk_sec_nand_yoy(text: str) -> dict[str, dict[str, Any]] | None:
    """Parse Sandisk Form 10-Q/10-K MD&A consolidated YoY exabytes and ASP per GB."""
    import html as html_lib

    body = re.sub(r"<ix:header>.*?</ix:header>", " ", text, flags=re.S | re.I)
    flat = re.sub(
        r"\s+",
        " ",
        html_lib.unescape(re.sub(r"<[^>]+>", " ", body)).replace("\u00a0", " "),
    ).replace("–", "-").replace("—", "-")
    anchor = re.search(r"Net revenue\s+(?:increased|decreased)\s+\d+(?:,\d+)*(?:\.\d+)?%.{0,1500}", flat, re.I)
    if not anchor:
        return None
    window = anchor.group(0)
    output: dict[str, dict[str, Any]] = {}

    asp_hit = re.search(
        r"primarily due to a\s+(?P<phrase>\d+(?:\.\d+)?\s*%)\s+(?P<dir>increase|decrease)\s+in\s+"
        r"(?:average selling prices\s*\([\"“]?ASP[\"”]?\)\s*per gigabyte|ASP\s*per\s*gigabyte|revenue\s*per\s*gigabyte)",
        window,
        re.I,
    )
    if asp_hit:
        low, high = percentage_interval(asp_hit.group("phrase"), direction=asp_hit.group("dir").lower())
        output["asp_yoy"] = {
            "value_low": low,
            "value_high": high,
            "reported_text": asp_hit.group(0).strip(),
            "reported_phrase": f"{asp_hit.group('phrase')} {asp_hit.group('dir')}",
        }

    bit_hit = re.search(
        r"(?:Total products sold\s+(?P<dir>increased|decreased)\s+(?:by\s+)?(?P<phrase>(?:almost|approximately|about|around)?\s*\d+(?:\.\d+)?\s*%)\s+on an exabyte basis|"
        r"The exabytes sold remained\s+(?P<flat>flat)\b|"
        r"(?P<and_phrase>\d+(?:\.\d+)?\s*%)\s+(?P<and_dir>increase|decrease)\s+in exabytes sold)",
        window,
        re.I,
    )
    if bit_hit:
        if bit_hit.group("flat"):
            low, high = 0.0, 0.0
            phrase = "flat"
        else:
            phrase = (bit_hit.group("phrase") or bit_hit.group("and_phrase")).strip()
            dir_word = (bit_hit.group("dir") or bit_hit.group("and_dir")).lower()
            direction = "decline" if dir_word in {"decreased", "decrease"} else "increase"
            low, high = percentage_interval(phrase, direction=direction)
            phrase = f"{phrase} {dir_word}"
        output["bit_shipments_yoy"] = {
            "value_low": low,
            "value_high": high,
            "reported_text": bit_hit.group(0).strip(),
            "reported_phrase": phrase,
        }
    return output or None


def generic(text: str) -> dict[str, dict[str, Any]] | None:
    flat = re.sub(r"\s+", " ", text.replace("–", "-").replace("—", "-"))
    flat = re.sub(r"(?i)\b(low|mid|high)-\s*to-", r"\1-to-", flat)
    patterns = {
        "bit_shipments": (
            r"(?i)(?:NAND\s+)?(?:bit shipments?|bit output|bit sales)\s+(?:were\s+)?"
            r"(?P<dir>up|down|increased|declined|decreased)\s+(?:in\s+)?(?:the\s+)?"
            r"(?P<phrase>(?:low|mid|high)(?:-to-(?:low|mid|high))?[- ]?"
            r"(?:single[- ]digit|double[- ]digit|teens|\d{2}s)|"
            r"(?:approximately|about|around)?\s*\d+(?:\.\d+)?\s*%)"
        ),
        "asp": (
            r"(?i)(?:NAND\s+)?(?:ASP|average selling price|prices?)\s+(?:were\s+)?"
            r"(?P<dir>up|down|increased|declined|decreased)\s+(?:in\s+)?(?:the\s+)?"
            r"(?P<phrase>(?:low|mid|high)(?:-to-(?:low|mid|high))?[- ]?"
            r"(?:single[- ]digit|double[- ]digit|teens|\d{2}s)|"
            r"(?:approximately|about|around)?\s*\d+(?:\.\d+)?\s*%)"
        ),
    }
    for match in re.finditer(r"(?i)\bNAND\b.{0,700}", flat):
        window = match.group(0)
        output: dict[str, dict[str, Any]] = {}
        hits = {name: re.search(pattern, window) for name, pattern in patterns.items()}
        positions = [hit.start() for hit in hits.values() if hit]
        if positions and re.search(r"(?i)\bDRAM\b", window[: min(positions)]):
            continue
        for name, hit in hits.items():
            if not hit:
                continue
            direction = (
                "decline"
                if hit.group("dir").lower() in {"down", "declined", "decreased"}
                else "increase"
            )
            low, high = percentage_interval(hit.group("phrase"), direction=direction)
            output[name] = {
                "value_low": low,
                "value_high": high,
                "reported_text": hit.group(0),
                "reported_phrase": hit.group("phrase"),
            }
        if output:
            return output
    return None


def row(
    source: dict[str, Any],
    period: dict[str, Any],
    concept: str,
    parsed: dict[str, Any],
) -> dict[str, Any]:
    names = {
        "micron": "Micron Technology, Inc.",
        "kioxia-holdings": "KIOXIA Holdings Corporation",
        "sandisk": "Sandisk Corporation",
        "samsung-electronics": "Samsung Electronics Co., Ltd.",
        "sk-hynix": "SK hynix Inc.",
    }
    return {
        "id": f"nand-kpi:{source['entity_id']}:{period['period_end']}:{concept}:actual",
        "entity_id": source["entity_id"],
        "concept_id": concept,
        "value_type": "actual",
        "value_low": parsed["value_low"],
        "value_high": parsed["value_high"],
        "unit": "ratio",
        "period_end": period["period_end"],
        "period_type": "quarter",
        "fiscal_year": period.get("fiscal_year"),
        "fiscal_period": period.get("fiscal_period"),
        "scope": "product",
        "segment": "NAND",
        "as_of": period["as_of"],
        "source_tier": "primary_company",
        "source_name": names.get(source["entity_id"], source["entity_id"]),
        "source_url": period["source_url"],
        "document_form": period.get("document_type"),
        "source_tag": "reported_qualitative_change",
        "reported_text": parsed["reported_text"],
        "reported_phrase": parsed.get("reported_phrase"),
        "normalization_method": BAND_POLICY_ID,
        "assumptions": [
            "Numeric bounds are a deterministic normalization of the preserved company phrase; "
            "the company did not report an exact point value."
        ],
        "quality_flags": ["normalized_qualitative_band"],
    }


def parse_document(
    source: dict[str, Any],
    document: dict[str, Any],
    content: bytes,
    content_type: str,
) -> list[dict[str, Any]]:
    is_pdf = content_type == "application/pdf" or content.startswith(b"%PDF")
    if source["adapter"] == "micron_prepared_remarks" and not is_pdf:
        raise ValueError(
            f"Micron prepared remarks must be a PDF, got {content_type}; "
            "check for an IR URL redirect"
        )
    text = pdf_text(content) if is_pdf else content.decode("utf-8", errors="replace")
    period = infer(text, document)
    if not period:
        return []
    period["source_url"] = document["source_url"]
    if source["adapter"] == "micron_prepared_remarks":
        parsed = extract_micron_nand_kpis(text)
    elif source["adapter"] == "kioxia_presentation":
        parsed = extract_kioxia_nand_kpis(text)
    elif source["adapter"] == "sandisk_sec_filing":
        parsed = extract_sandisk_sec_nand_yoy(text)
    else:
        parsed = generic(text)
    if not parsed:
        return []
    output = []
    if parsed.get("asp"):
        output.append(row(source, period, "nand_asp_change_qoq", parsed["asp"]))
    if parsed.get("bit_shipments"):
        output.append(
            row(
                source,
                period,
                "nand_bit_shipments_change_qoq",
                parsed["bit_shipments"],
            )
        )
    if parsed.get("asp_yoy"):
        output.append(row(source, period, "nand_asp_change_yoy", parsed["asp_yoy"]))
    if parsed.get("bit_shipments_yoy"):
        output.append(
            row(
                source,
                period,
                "nand_bit_shipments_change_yoy",
                parsed["bit_shipments_yoy"],
            )
        )
    return output


def previous_source_map(previous_state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    sources = previous_state.get("sources", []) if isinstance(previous_state, dict) else []
    return {
        str(item.get("entity_id")): dict(item)
        for item in sources
        if isinstance(item, dict) and item.get("entity_id")
    }


def add_issue(
    state: dict[str, Any],
    *,
    entity_id: str,
    url: str | None,
    error: Exception | None = None,
    code: str | None = None,
    fatal: bool = False,
) -> None:
    issue = {
        "entity_id": entity_id,
        "url": url,
        "fatal": fatal,
    }
    if error is not None:
        issue.update(
            {
                "code": code or "fetch_or_parse_error",
                "error": type(error).__name__,
                "message": str(error)[:300],
            }
        )
    else:
        issue["code"] = code or "unknown"
    state["issues"].append(issue)


def collect_source(
    source: dict[str, Any],
    previous_source: dict[str, Any],
    rows: dict[str, dict[str, Any]],
    state: dict[str, Any],
) -> dict[str, Any]:
    entity_id = source["entity_id"]
    checked_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    previous_documents = previous_document_map(previous_source)
    previous_pages = previous_document_map({"documents": previous_source.get("pages", [])})
    documents = {
        item["source_url"]: {**item, "registered": True}
        for item in source.get("documents", [])
    }
    page_candidates: list[dict[str, Any]] = []
    information: dict[str, Any] = {
        "entity_id": entity_id,
        "checked_urls": [],
        "discovered_urls": [],
        "parsed_documents": [],
        "new_observations": 0,
        "documents": [],
        "pages": [],
        "skipped_documents": [],
        "skipped_pages": [],
    }

    for discovery_url in source.get("discovery_urls", []):
        try:
            body, content_type = fetch(discovery_url)
            information["checked_urls"].append(discovery_url)
            if content_type != "text/html":
                continue
            for item in links(discovery_url, body, source["official_domains"]):
                information["discovered_urls"].append(item["url"])
                candidate = {
                    "source_url": item["url"],
                    "discovery_rank": item["discovery_rank"],
                    "link_text": item["text"],
                }
                if item["url"].lower().endswith(".pdf") or "static-files" in item["url"]:
                    documents.setdefault(item["url"], candidate)
                else:
                    page_candidates.append(candidate)
        except Exception as exc:
            add_issue(
                state,
                entity_id=entity_id,
                url=discovery_url,
                error=exc,
                code="discovery_fetch_failed",
            )

    for eir_url in source.get("discovery_eir_urls", []):
        try:
            body, _ = fetch(eir_url)
            information["checked_urls"].append(eir_url)
            raw_js = body.decode("utf-8", errors="replace")
            payload = json.loads(raw_js[raw_js.find("{"):raw_js.rfind("}") + 1])
            for rank, item in enumerate(payload.get("item", [])):
                link = str(item.get("link") or "")
                title = str(item.get("title") or "")
                if (
                    link.lower().endswith(".pdf")
                    and "ir_material" in link
                    and "financial results" in title.lower()
                    and "with script" not in title.lower()
                    and allowed(link, source["official_domains"])
                ):
                    information["discovered_urls"].append(link)
                    documents.setdefault(
                        link,
                        {
                            "source_url": link,
                            "discovery_rank": rank,
                            "link_text": title,
                        },
                    )
        except Exception as exc:
            add_issue(
                state,
                entity_id=entity_id,
                url=eir_url,
                error=exc,
                code="discovery_eir_fetch_failed",
            )

    selected_pages, skipped_pages = select_candidates(
        page_candidates,
        previous_pages,
        limit=PAGE_LIMIT,
    )
    information["skipped_pages"] = skipped_pages
    for page in selected_pages:
        url = page["source_url"]
        previous = previous_pages.get(url)
        try:
            body, content_type = fetch(url)
            information["checked_urls"].append(url)
            digest = content_sha256(body)
            if content_type == "text/html":
                for item in links(url, body, source["official_domains"]):
                    information["discovered_urls"].append(item["url"])
                    if item["url"].lower().endswith(".pdf") or "static-files" in item["url"]:
                        documents.setdefault(
                            item["url"],
                            {
                                "source_url": item["url"],
                                "discovery_rank": item["discovery_rank"],
                                "link_text": item["text"],
                            },
                        )
            information["pages"].append(
                build_document_state(
                    candidate=page,
                    previous=previous,
                    checked_at=checked_at,
                    content_hash=digest,
                    parse_status="parsed",
                )
            )
        except Exception as exc:
            information["pages"].append(
                build_document_state(
                    candidate=page,
                    previous=previous,
                    checked_at=checked_at,
                    content_hash=None,
                    parse_status="error",
                    error=exc,
                )
            )
            add_issue(
                state,
                entity_id=entity_id,
                url=url,
                error=exc,
                code="intermediate_page_failed",
                fatal=previous is None,
            )

    selected_documents, skipped_documents = select_candidates(
        documents.values(),
        previous_documents,
        limit=DOCUMENT_LIMIT,
    )
    information["candidate_document_count"] = len(documents)
    information["selected_document_count"] = len(selected_documents)
    information["skipped_documents"] = skipped_documents

    for document in selected_documents:
        url = document["source_url"]
        previous = previous_documents.get(url)
        try:
            content, content_type = fetch(url)
            information["checked_urls"].append(url)
            digest = content_sha256(content)
            if should_parse_document(previous, digest):
                additions = parse_document(source, document, content, content_type)
                for addition in additions:
                    rows[addition["id"]] = addition
                parse_status = "parsed" if additions else "no_kpi"
            else:
                additions = []
                parse_status = "unchanged"
            if additions:
                information["parsed_documents"].append(url)
                information["new_observations"] += len(additions)
            information["documents"].append(
                build_document_state(
                    candidate=document,
                    previous=previous,
                    checked_at=checked_at,
                    content_hash=digest,
                    parse_status=parse_status,
                    observation_count=len(additions),
                )
            )
        except Exception as exc:
            information["documents"].append(
                build_document_state(
                    candidate=document,
                    previous=previous,
                    checked_at=checked_at,
                    content_hash=None,
                    parse_status="error",
                    error=exc,
                )
            )
            add_issue(
                state,
                entity_id=entity_id,
                url=url,
                error=exc,
                code="document_fetch_or_parse_failed",
                fatal=previous is None,
            )

    current_document_urls = {
        item["source_url"] for item in information["documents"]
    }
    for url, previous in previous_documents.items():
        if url not in current_document_urls:
            information["documents"].append(previous)

    current_page_urls = {item["source_url"] for item in information["pages"]}
    for url, previous in previous_pages.items():
        if url not in current_page_urls:
            information["pages"].append(previous)

    information["documents"].sort(key=lambda item: item["source_url"])
    information["pages"].sort(key=lambda item: item["source_url"])
    information["discovered_urls"] = list(dict.fromkeys(information["discovered_urls"]))
    information["checked_urls"] = list(dict.fromkeys(information["checked_urls"]))
    return information


def validate_rows(rows: list[dict[str, Any]]) -> None:
    for item in rows:
        if not str(item.get("source_url", "")).startswith("https://"):
            raise ValueError(f"Non-HTTPS source: {item.get('id')}")
        if (
            item.get("value_type") == "actual"
            and item.get("concept_id")
            in {
                "nand_asp_change_qoq",
                "nand_bit_shipments_change_qoq",
                "nand_asp_change_yoy",
                "nand_bit_shipments_change_yoy",
            }
            and (
                not item.get("reported_text")
                or item.get("normalization_method") != BAND_POLICY_ID
            )
        ):
            raise ValueError(f"Untraceable NAND actual: {item.get('id')}")


def collection_snapshot(
    observations: Iterable[dict[str, Any]], sources: list[dict[str, Any]], *, today: date,
) -> tuple[list[dict], list[dict]]:
    inputs = [
        {"entity_id": str(source["entity_id"]),
         "required": bool(source.get("require_current_observation", False)),
         "max_observation_age_days": source.get("max_observation_age_days"),
         "max_age_days": int(limit) if isinstance(limit := source.get("max_observation_age_days"), int) else None}
        for source in sources
    ]
    rows = [{"record": row, "observed_day": day.isoformat() if (day := _parse_seen_date(row.get("period_end"))) else None}
            for row in observations]
    with tempfile.TemporaryDirectory(prefix="nand-freshness-") as temp:
        work = Path(temp)
        source, output = work / "input.json", work / "result.json"
        source.write_text(json.dumps({"today": today.isoformat(), "observations": rows,
                                      "sources": inputs}, ensure_ascii=False), encoding="utf-8")
        subprocess.run(
            ["uv", "run", "--no-project", "--with", "dbt-duckdb==1.11.0", "dbt", "run",
             "--profiles-dir", ".", "--target-path", str(work), "--log-path", str(work),
             "--select", "mart_nand_collection_freshness", "--vars", json.dumps({
                 "nand_collection_input": str(source), "nand_collection_export": str(output)})],
            cwd=ROOT / "dbt", check=True,
            env={**os.environ, "SEMICON_DBT_DATABASE": str(work / "nand.duckdb")},
        )
        exported = json.loads(output.read_text(encoding="utf-8"))
    return ([item["record"] for item in exported if item["kind"] == "observation"],
            [item["record"] for item in exported if item["kind"] == "freshness"])


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--offline", action="store_true")
    args = parser.parse_args()

    registry = load(SOURCE)
    ledger = load(LEDGER, {"observations": []})
    previous_state = load(STATE, {})
    rows = {item["id"]: item for item in ledger.get("observations", [])}
    generated_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    state: dict[str, Any] = {
        "schema_version": "nand-kpi-collection-state.v2",
        "generated_at": generated_at,
        "offline": args.offline,
        "limits": {"pages_per_source": PAGE_LIMIT, "documents_per_source": DOCUMENT_LIMIT},
        "sources": [],
        "freshness": [],
        "issues": [],
    }

    if not args.offline:
        previous_sources = previous_source_map(previous_state)
        for source in registry["sources"]:
            state["sources"].append(
                collect_source(
                    source,
                    previous_sources.get(source["entity_id"], {}),
                    rows,
                    state,
                )
            )

    ordered, state["freshness"] = collection_snapshot(rows.values(), registry["sources"], today=date.today())
    validate_rows(ordered)

    for audit in state["freshness"]:
        if audit["status"] in {"missing", "stale"}:
            add_issue(
                state,
                entity_id=audit["entity_id"],
                url=None,
                code=f"freshness_{audit['status']}",
                fatal=True,
            )

    ledger["observations"] = ordered
    LEDGER.write_text(
        json.dumps(ledger, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    STATE.write_text(
        json.dumps(state, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )

    fatal_issues = [item for item in state["issues"] if item.get("fatal")]
    print(
        "nand_kpi_update="
        f"observations={len(ordered)} issues={len(state['issues'])} "
        f"fatal_issues={len(fatal_issues)} offline={args.offline}"
    )
    if fatal_issues:
        print(
            "nand_kpi_fatal_issues="
            + json.dumps(fatal_issues, ensure_ascii=False, sort_keys=True)
        )
        raise RuntimeError(
            f"NAND collection failed closed with {len(fatal_issues)} fatal issue(s); see {STATE}"
        )


if __name__ == "__main__":
    main()
