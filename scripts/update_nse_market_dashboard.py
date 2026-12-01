#!/usr/bin/env python3
"""Update the NSE market dashboard datasets from the NSE Daily Price List PDF.

The NSE publishes a dated PDF at DD-MMM-YY.pdf. This script downloads the
requested trading day's file, validates it, extracts listed-security prices,
index closes and headline market statistics, then appends the results to CSV
history files used by the Jekyll dashboard.

Missing PDFs are a normal no-op (weekends, holidays, or a late publication).
A PDF that exists but cannot be parsed confidently raises an error and leaves
existing CSV files untouched.
"""

from __future__ import annotations

import csv
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterable

BASE_URL = "https://www.nse.co.ke/wp-content/uploads/{stamp}.pdf"
NSE_PAGE = "https://www.nse.co.ke/"
PRICES_FILE = Path("nse-market-prices.csv")
INDICES_FILE = Path("nse-market-indices.csv")
SUMMARY_FILE = Path("nse-market-summary.csv")
USER_AGENT = "Mozilla/5.0 (compatible; KenyaMMFCalculator/1.0; +https://kenyammfcalculator.co.ke/)"

PRICE_FIELDS = [
    "Date", "Sector", "Security", "ISIN", "Trading Status", "52W High", "52W Low",
    "High", "Low", "VWAP", "Previous Price", "Change", "Change (%)", "Volume", "Source"
]
INDEX_FIELDS = ["Date", "Index", "Close", "Change", "Previous", "Change (%)", "Source"]
SUMMARY_FIELDS = [
    "Date", "Market Capitalization (KES bn)", "Previous Market Capitalization (KES bn)",
    "Shares Traded", "Previous Shares Traded", "Equity Turnover (KES)",
    "Previous Equity Turnover (KES)", "Total Deals", "Previous Total Deals", "Source"
]

SECTORS = [
    "AGRICULTURAL", "AUTOMOBILES & ACCESSORIES", "BANKING", "COMMERCIAL AND SERVICES",
    "CONSTRUCTION & ALLIED", "ENERGY & PETROLEUM", "INSURANCE", "INVESTMENT",
    "INVESTMENT SERVICES", "MANUFACTURING & ALLIED", "TELECOMMUNICATION",
    "REAL ESTATE INVESTMENT TRUST", "EXCHANGE TRADED FUNDS"
]
INDEX_NAMES = [
    "NSE All Share Index (NASI)", "NSE 20 Share Index", "NSE 25 Share Index",
    "NSE 10 Share Index", "NSE Banking Sector Index"
]
# The main board currently contains roughly 70 quoted securities. A lower
# bound of 65 leaves room for legitimate listings changes while preventing a
# partial OCR result (such as the previous 63-row extract) from being saved.
MIN_SECURITY_ROWS = 65

@dataclass(frozen=True)
class OCRWord:
    text: str
    left: int
    top: int
    width: int
    height: int
    confidence: float

    @property
    def center_y(self) -> float:
        return self.top + self.height / 2


def url_for(day: date) -> str:
    return BASE_URL.format(stamp=day.strftime("%d-%b-%y").upper())


def download_pdf(day: date) -> tuple[bytes | None, str]:
    local_path = os.environ.get("NSE_PDF_PATH", "").strip()
    if local_path:
        p = Path(local_path)
        return p.read_bytes(), p.resolve().as_uri()

    url = url_for(day)
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/pdf,*/*;q=0.8",
        "Referer": NSE_PAGE,
    })
    try:
        with urllib.request.urlopen(req, timeout=40) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None, url
        raise
    except urllib.error.URLError as exc:
        raise RuntimeError(f"could not reach NSE: {exc}") from exc

    return body, url


def require_pdf(body: bytes) -> None:
    if not body.startswith(b"%PDF") or len(body) < 50_000:
        raise ValueError("NSE response was not a usable PDF")


def run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        env = os.environ.copy()
        if cmd and Path(cmd[0]).name == "tesseract":
            env.setdefault("OMP_THREAD_LIMIT", "1")
        return subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=75, env=env)
    except FileNotFoundError as exc:
        raise RuntimeError(f"required command not found: {cmd[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"{cmd[0]} timed out") from exc
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"{cmd[0]} failed: {exc.stderr.strip()}") from exc


def extract_page_images(pdf_path: Path, tmpdir: Path) -> list[Path]:
    prefix = tmpdir / "nse-daily"
    run(["pdfimages", "-f", "1", "-l", "2", "-png", str(pdf_path), str(prefix)])
    images = sorted(tmpdir.glob("nse-daily-*.png"))
    if len(images) < 2:
        raise ValueError("NSE Daily Price List did not contain the expected first two page images")
    # Current NSE files contain one large full-page image per page. If extra assets
    # appear, the two largest are the actual table pages; retain their filename order.
    if len(images) > 2:
        images = sorted(sorted(images, key=lambda p: p.stat().st_size, reverse=True)[:2])
    return images



def imagemagick_tool() -> str:
    from shutil import which
    tool = which("magick") or which("convert")
    if not tool:
        raise RuntimeError("ImageMagick is required for NSE dashboard OCR")
    return tool


def image_dimensions(image: Path) -> tuple[int, int]:
    tool = imagemagick_tool()
    if Path(tool).name == "magick":
        proc = run([tool, "identify", "-format", "%w %h", str(image)])
    else:
        proc = run(["identify", "-format", "%w %h", str(image)])
    parts = proc.stdout.strip().split()
    if len(parts) < 2:
        raise RuntimeError("could not determine NSE page image dimensions")
    return int(parts[0]), int(parts[1])


def crop_top(image: Path, tmpdir: Path, name: str, height_ratio: float) -> Path:
    tool = imagemagick_tool()
    w, h = image_dimensions(image)
    out = tmpdir / f"{name}.png"
    geometry = f"{w}x{int(h * height_ratio)}+0+0"
    if Path(tool).name == "magick":
        run([tool, str(image), "-crop", geometry, "+repage", str(out)])
    else:
        run([tool, str(image), "-crop", geometry, "+repage", str(out)])
    return out

def tesseract_words(image: Path, psm: int = 3) -> list[OCRWord]:
    proc = run(["tesseract", str(image), "stdout", "-l", "eng", "--psm", str(psm), "tsv"])
    reader = csv.DictReader(proc.stdout.splitlines(), delimiter="\t")
    out: list[OCRWord] = []
    for row in reader:
        text = (row.get("text") or "").strip()
        if not text:
            continue
        try:
            conf = float(row.get("conf") or -1)
            left = int(row.get("left") or 0)
            top = int(row.get("top") or 0)
            width = int(row.get("width") or 0)
            height = int(row.get("height") or 0)
        except ValueError:
            continue
        if conf < 5 or width <= 0 or height <= 0:
            continue
        out.append(OCRWord(text, left, top, width, height, conf))
    return out


def cluster_lines(words: list[OCRWord]) -> list[list[OCRWord]]:
    if not words:
        return []
    heights = sorted(w.height for w in words)
    median_height = heights[len(heights) // 2]
    tolerance = max(5.0, min(20.0, median_height * 0.62))
    lines: list[list[OCRWord]] = []
    centers: list[float] = []
    for word in sorted(words, key=lambda w: (w.center_y, w.left)):
        idx = None
        best = None
        for i in range(max(0, len(lines) - 5), len(lines)):
            dist = abs(word.center_y - centers[i])
            if dist <= tolerance and (best is None or dist < best):
                idx, best = i, dist
        if idx is None:
            lines.append([word])
            centers.append(word.center_y)
        else:
            lines[idx].append(word)
            centers[idx] = sum(w.center_y for w in lines[idx]) / len(lines[idx])
    for line in lines:
        line.sort(key=lambda w: w.left)
    return sorted(lines, key=lambda line: sum(w.center_y for w in line) / len(line))


def line_text(line: Iterable[OCRWord]) -> str:
    return " ".join(w.text for w in line)


def normalized(text: str) -> str:
    return re.sub(r"[^A-Z0-9]+", " ", text.upper()).strip()


def parse_num(raw: str) -> float | None:
    s = re.sub(r"[^0-9.,-]", "", raw.strip())
    if not s or s in {"-", ".", ","}:
        return None
    if "." in s and "," in s:
        s = s.replace(",", "")
    elif "," in s:
        if re.fullmatch(r"\d{1,3}(?:,\d{3})+", s):
            s = s.replace(",", "")
        elif s.count(",") == 1 and len(s.rsplit(",", 1)[1]) <= 2:
            s = s.replace(",", ".")
        else:
            s = s.replace(",", "")
    try:
        return float(s)
    except ValueError:
        return None


def parse_market_cap(raw: str) -> float | None:
    """Parse NSE market capitalisation reported in KES billions.

    OCR occasionally reads a decimal point as a comma or drops it entirely,
    turning values such as 4,121.653 into 4,121,653 or 4121653.
    """
    value = parse_num(raw)
    if value is None:
        return None

    # A value this large is not plausible when the source unit is KES billion.
    # Restore the three decimal places used by the NSE market-cap figure.
    if value >= 100_000:
        repaired = value / 1000
        if 100 <= repaired < 100_000:
            return repaired

    return value


def fmt_number(v: float | None, decimals: int = 2) -> str:
    if v is None:
        return ""
    return f"{v:.{decimals}f}".rstrip("0").rstrip(".")


def clean_isin(raw: str) -> str:
    s = re.sub(r"[^A-Za-z0-9]", "", raw).upper()
    # Tesseract sometimes duplicates the first K (kKE... -> KKE...).
    if s.startswith("KKE"):
        s = s[1:]
    # Common OCR error in the country prefix.
    if len(s) >= 2 and s[0] == "K" and s[1] in {"E", "F"}:
        s = "KE" + s[2:]

    # Umeme's UG prefix is occasionally read as U6 by Tesseract.
    # An ISIN always starts with a two-letter country code, so this
    # targeted repair is safe for the known NSE Uganda-listed counter.
    if len(s) == 12 and s.startswith("U6"):
        s = "UG" + s[2:]

    return s


def clean_security(text: str) -> str:
    text = re.sub(r"\s+", " ", text).strip(" -")
    text = re.sub(r"\bB\.0\.C\b", "B.O.C", text, flags=re.I)
    return text


def price_from_bucket(line: list[OCRWord], lo: float, hi: float, width: int) -> tuple[float | None, str]:
    vals = [w for w in line if lo * width <= w.left < hi * width]
    if not vals:
        return None, ""
    raw = "".join(w.text for w in vals)
    return parse_num(raw), raw


def repair_price(value: float | None, raw: str, week_high: float | None) -> float | None:
    if value is None or week_high is None or week_high <= 0:
        return value
    # OCR sometimes drops the decimal point (1.99 -> 199, 7.54 -> 754).
    if re.fullmatch(r"\d{2,4}", re.sub(r"\D", "", raw)) and value > max(week_high * 3, 25):
        for divisor in (100, 10):
            candidate = value / divisor
            if 0 < candidate <= week_high * 1.5:
                return candidate
    return value


def repair_week_high(value: float | None, raw: str, week_low: float | None) -> float | None:
    if value is None or week_low is None or week_low <= 0:
        return value
    # A dropped decimal in the 52-week high cannot be repaired by repair_price,
    # because that value is itself the reference used for the other columns.
    # NSE prices are printed with two decimals, so a bare 3-4 digit OCR token is
    # safely tested as cents first (178 -> 1.78), then tenths.
    digits = re.sub(r"\D", "", raw)
    if re.fullmatch(r"\d{3,4}", digits) and value > 25:
        for divisor in (100, 10):
            candidate = value / divisor
            if candidate >= week_low:
                return candidate
    return value


def repair_week_low(value: float | None, raw: str, week_high: float | None) -> float | None:
    # Repair a dropped decimal point in the 52-week low.
    # Example: OCR can read 1.91 as 191.
    if value is None or week_high is None or week_high <= 0:
        return value

    digits = re.sub(r"\D", "", raw)
    if re.fullmatch(r"\d{3,4}", digits) and value > week_high:
        for divisor in (100, 10):
            candidate = value / divisor
            if 0 < candidate <= week_high:
                return candidate

    return repair_price(value, raw, week_high)


def parse_security_rows(words: list[OCRWord], image_width: int, source: str, as_of: date) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    sector = ""
    for line in cluster_lines(words):
        text = line_text(line)
        n = normalized(text)
        if "NSE ALL SHARE INDEX" in n or "CORPORATE ACTIONS" in n or "UNQUOTED SECURITIES PLATFORM" in n:
            break
        isin_words = [w for w in line if 0.35 * image_width <= w.left < 0.43 * image_width]
        has_security_isin = any(len(clean_isin(w.text)) >= 9 for w in isin_words)
        matched_sector = next((s for s in sorted(SECTORS, key=len, reverse=True) if normalized(s) in n), None)
        # Company names can contain a sector label (for example CIC Insurance,
        # Centum Investment and Carbacid Investments). Only a label without an
        # ISIN in the security column is a genuine section heading.
        if matched_sector and not has_security_isin:
            sector = matched_sector.title().replace("&", "&")
            continue
        if not sector:
            continue

        hi52, hi52_raw = price_from_bucket(line, 0.025, 0.085, image_width)
        # The name column begins at 14% of the page width. Using 14.5% here
        # occasionally pulled the first company-name token into the numeric
        # bucket and caused the entire row to be discarded.
        lo52, lo52_raw = price_from_bucket(line, 0.085, 0.14, image_width)
        hi52 = repair_week_high(hi52, hi52_raw, lo52)
        if hi52 is not None:
            lo52 = repair_week_low(lo52, lo52_raw, hi52)
        if hi52 is None or lo52 is None or not isin_words:
            continue
        isin = clean_isin("".join(w.text for w in isin_words))
        if len(isin) < 9:
            continue

        name_words = [w.text for w in line if 0.14 * image_width <= w.left < 0.35 * image_width]
        security = clean_security(" ".join(name_words))
        if len(security) < 3:
            continue
        status_words = [w.text for w in line if 0.43 * image_width <= w.left < 0.50 * image_width]
        status = " ".join(status_words).strip()

        high, high_raw = price_from_bucket(line, 0.50, 0.60, image_width)
        low, low_raw = price_from_bucket(line, 0.60, 0.68, image_width)
        vwap, vwap_raw = price_from_bucket(line, 0.68, 0.78, image_width)
        # The NSE right-aligns volumes: wide numbers can begin before 86%.
        # Split the previous-price/volume columns at 83% instead.
        previous, previous_raw = price_from_bucket(line, 0.78, 0.83, image_width)
        volume, _ = price_from_bucket(line, 0.83, 0.99, image_width)

        high = repair_price(high, high_raw, hi52)
        low = repair_price(low, low_raw, hi52)
        vwap = repair_price(vwap, vwap_raw, hi52)
        previous = repair_price(previous, previous_raw, hi52)

        change = (vwap - previous) if vwap is not None and previous is not None else None
        change_pct = (change / previous * 100) if change is not None and previous not in (None, 0) else None

        rows.append({
            "Date": as_of.isoformat(), "Sector": sector, "Security": security, "ISIN": isin,
            "Trading Status": status, "52W High": fmt_number(hi52), "52W Low": fmt_number(lo52),
            "High": fmt_number(high), "Low": fmt_number(low), "VWAP": fmt_number(vwap),
            "Previous Price": fmt_number(previous), "Change": fmt_number(change),
            "Change (%)": fmt_number(change_pct), "Volume": str(int(volume)) if volume is not None else "",
            "Source": source,
        })
    return rows


def parse_indices(words: list[OCRWord], source: str, as_of: date) -> list[dict[str, str]]:
    matches: list[tuple[float, float, float]] = []
    pat = re.compile(r"\b(Up|Down)\s+([0-9.,]+)\s+points?\s+to\s+close\s+at\s+([0-9.,]+)", re.I)
    for line in cluster_lines(words):
        text = line_text(line)
        m = pat.search(text)
        if not m:
            continue
        change = parse_num(m.group(2))
        close = parse_num(m.group(3))
        if change is None or close is None:
            continue
        if m.group(1).lower() == "down":
            change = -change
        y = sum(w.center_y for w in line) / len(line)
        matches.append((y, change, close))
    matches.sort()
    if len(matches) < 5:
        raise ValueError(f"found only {len(matches)} of 5 NSE index closes")
    out: list[dict[str, str]] = []
    for name, (_y, change, close) in zip(INDEX_NAMES, matches[:5]):
        previous = close - change
        pct = change / previous * 100 if previous else None
        out.append({
            "Date": as_of.isoformat(), "Index": name, "Close": fmt_number(close, 3),
            "Change": fmt_number(change, 3), "Previous": fmt_number(previous, 3),
            "Change (%)": fmt_number(pct), "Source": source,
        })
    return out


def parse_indices_with_recovery(
    words: list[OCRWord], page2: Path, tmpdir: Path, source: str, as_of: date
) -> list[dict[str, str]]:
    """Retry a cropped index panel when the primary OCR misses a row.

    NSE's page-two index table always lists NASI, NSE 20, NSE 25, NSE 10,
    and the Banking Sector Index in that order. Existing parse_indices()
    validates all five; this fallback does not relax that requirement.
    """
    try:
        return parse_indices(words, source, as_of)
    except ValueError as exc:
        if "found only" not in str(exc) or "NSE index closes" not in str(exc):
            raise
        original_error = exc
        print(f"Index OCR incomplete: {exc}. Retrying the index panel with alternate OCR.")

    pattern = re.compile(
        r"\b(Up|Down)\s+([0-9.,]+)\s+points?\s+to\s+close\s+at\s+([0-9.,]+)",
        re.I,
    )

    def signatures(ocr_words: list[OCRWord]) -> list[tuple[float, float]]:
        pairs = []
        for line in cluster_lines(ocr_words):
            m = pattern.search(line_text(line))
            if not m:
                continue
            change, close = parse_num(m.group(2)), parse_num(m.group(3))
            if change is not None and close is not None:
                pairs.append((change if m.group(1).lower() == "up" else -change, close))
        return pairs

    primary_pairs = signatures(words)

    # Crop the left-hand index box rather than OCRing the entire crowded PDF.
    # NSE's 2480x3507 page layout places the five index closes in this zone.
    width, height = image_dimensions(page2)
    x0, y0 = int(width * 0.125), int(height * 0.235)
    x1, y1 = int(width * 0.445), int(height * 0.410)
    if x1 <= x0 or y1 <= y0:
        raise original_error
    panel = tmpdir / "nse-index-recovery.png"
    tool = imagemagick_tool()
    run([
        tool, str(page2), "-crop", f"{x1-x0}x{y1-y0}+{x0}+{y0}",
        "+repage", str(panel),
    ])

    for scale in (1, 2):
        candidate_image = panel
        if scale == 2:
            candidate_image = tmpdir / "nse-index-recovery-2x.png"
            run([tool, str(panel), "-resize", "200%", str(candidate_image)])
        for psm in (6, 3, 11):
            candidate_words = tesseract_words(candidate_image, psm)
            recovered_pairs = signatures(candidate_words)
            if len(recovered_pairs) != 5:
                continue

            # The known primary readings must agree with the recovered five;
            # otherwise don't publish a questionable number or shifted index.
            if any(
                not any(
                    abs(old_change - new_change) <= 0.015
                    and abs(old_close - new_close) <= 0.015
                    for new_change, new_close in recovered_pairs
                )
                for old_change, old_close in primary_pairs
            ):
                print(f"Rejected index OCR PSM {psm}, scale {scale}x: "
                      "readings disagree with the primary OCR.")
                continue

            recovered = parse_indices(candidate_words, source, as_of)
            if len(recovered) == 5:
                print(f"Recovered all five NSE index closes using "
                      f"cropped panel PSM {psm}, scale {scale}x.")
                return recovered

    # Keep the existing fail-closed behavior; do not invent a fifth index value.
    raise ValueError(
        f"{original_error}; cropped-panel OCR also could not verify all five indices"
    ) from original_error


def crop_summary_text(page2: Path, tmpdir: Path) -> str:
    # Crop is expressed as percentages so small template-size changes remain safe.
    # ImageMagick is installed in the Actions workflow specifically for this crop.
    tool = imagemagick_tool()
    w, h = image_dimensions(page2)
    x, y = int(w * 0.70), int(h * 0.27)
    cw, ch = int(w * 0.28), int(h * 0.33)
    crop = tmpdir / "market-summary.png"
    if Path(tool).name == "magick":
        run([tool, str(page2), "-crop", f"{cw}x{ch}+{x}+{y}", "+repage", str(crop)])
    else:
        run([tool, str(page2), "-crop", f"{cw}x{ch}+{x}+{y}", "+repage", str(crop)])
    return run(["tesseract", str(crop), "stdout", "-l", "eng", "--psm", "11"]).stdout




def _nse_summary_layout(page2: Path, tmpdir: Path) -> dict | None:
    """Locate NSE's four stacked grey summary headers in the right-hand panel.

    This detects the *actual* vertical position of the four summary tables,
    which can shift when the daily-price-list template gains a new security.
    Uses ImageMagick's RGB output; no Pillow/OpenCV dependency is required.
    Results are cached within the current processing run.
    """
    import json
    import subprocess

    cache = tmpdir / "nse-summary-layout.json"
    if cache.is_file():
        return json.loads(cache.read_text(encoding="utf-8"))

    width, height = image_dimensions(page2)
    sw, sh = max(1, round(width / 4)), max(1, round(height / 4))
    proc = subprocess.run(
        [imagemagick_tool(), str(page2), "-resize", f"{sw}x{sh}!",
         "-depth", "8", "rgb:-"],
        check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=75,
    )
    pixels = proc.stdout
    if len(pixels) != sw * sh * 3:
        raise ValueError(
            f"Unexpected summary image scan length: {len(pixels)}; "
            f"expected {sw * sh * 3}"
        )

    # Grey table headers are broad horizontal rectangles in the right 1/3
    # of the page; filter out the ordinary black grid lines and colored rows.
    groups = []
    for y in range(int(sh * .17), int(sh * .74)):
        xs = []
        for x in range(int(sw * .63), int(sw * .97)):
            i = (y * sw + x) * 3
            r, g, b = pixels[i], pixels[i+1], pixels[i+2]
            if 100 <= r <= 160 and abs(r-g) <= 9 and abs(r-b) <= 9:
                xs.append(x)
        if len(xs) < sw * .13 or xs[-1] - xs[0] < sw * .14:
            continue
        if not groups or y - groups[-1][-1][0] > 2:
            groups.append([])
        groups[-1].append((y, min(xs), max(xs)))

    bands = []
    for group in groups:
        if len(group) < 3:
            continue
        bands.append((
            group[0][0] / sh,
            group[-1][0] / sh,
            min(item[1] for item in group) / sw,
            max(item[2] for item in group) / sw,
        ))

    # These four tables should have similar left/right edges and near-equal
    # row spacing. Do not guess at positions if the geometry is ambiguous.
    candidates = []
    for j in range(len(bands)-3):
        b = bands[j:j+4]
        gaps = [b[k+1][0] - b[k][0] for k in range(3)]
        if not all(.030 <= gap <= .075 for gap in gaps):
            continue
        if max(gaps) - min(gaps) > .018:
            continue
        if max(v[2] for v in b) - min(v[2] for v in b) > .025:
            continue
        if max(v[3] for v in b) - min(v[3] for v in b) > .025:
            continue
        if not all(.14 <= v[3] - v[2] <= .28 for v in b):
            continue
        candidates.append(b)

    if len(candidates) != 1:
        print(f"Warning: NSE summary panel detection found "
              f"{len(candidates)} candidate layouts, grey bands={bands[:12]}; "
              "falling back to fixed coordinates.")
        cache.write_text("null", encoding="utf-8")
        return None

    selected = candidates[0]
    gaps = [selected[k+1][0] - selected[k][0] for k in range(3)]
    step = sorted(gaps)[1]
    left = sum(v[2] for v in selected) / 4
    right = sum(v[3] for v in selected) / 4
    mid = left + .545 * (right-left)
    keys = ("market_cap", "shares", "turnover", "deals")
    result = {
        "rows": {
            key: [band[0] + .50 * step, band[0] + .85 * step]
            for key, band in zip(keys, selected)
        },
        "columns": {
            "today": [left + .002, mid],
            "previous": [mid, right + .006],
        },
    }
    print(
        "Auto-located NSE summary panel: "
        + ", ".join(f"{key} y={result['rows'][key][0]:.4f}"
                    for key in keys)
        + f"; x={left:.4f}-{right:.4f}"
    )
    cache.write_text(json.dumps(result), encoding="utf-8")
    return result

def _read_nse_summary_cell(
    page2: Path, tmpdir: Path, label: str, column: str,
) -> float:
    """Read one NSE summary value, checking agreement across OCR modes.

    The figures occupy separate boxed rows in the page-two daily price list.
    Reading each box prevents incidental numbers from the surrounding index or
    corporate-actions tables from shifting all the summary fields.
    """
    from collections import Counter

    # Relative coordinates in the NSE 2480x3507 page-image template.
    # Top and bottom are chosen to include only each row's numeric value.
    row_limits = {
        "market_cap": (0.307, 0.323),
        "shares": (0.353, 0.370),
        "turnover": (0.398, 0.416),
        "deals": (0.445, 0.461),
    }
    column_limits = {
        "today": (0.720, 0.818),
        "previous": (0.818, 0.908),
    }
    if label not in row_limits or column not in column_limits:
        raise ValueError(f"Unknown NSE summary cell: {label}/{column}")

    # Use image-derived positions; fixed values remain a fail-safe fallback.
    layout = _nse_summary_layout(page2, tmpdir)
    if layout:
        row_limits = layout["rows"]
        column_limits = layout["columns"]

    width, height = image_dimensions(page2)
    ystart, yend = row_limits[label]
    xstart, xend = column_limits[column]
    x0, x1 = int(width * xstart), int(width * xend)
    y0, y1 = int(height * ystart), int(height * yend)
    crop = tmpdir / f"nse-summary-{label}-{column}.png"
    run([
        imagemagick_tool(), str(page2),
        "-crop", f"{x1-x0}x{y1-y0}+{x0}+{y0}",
        "+repage", "-resize", "300%", str(crop),
    ])

    values: list[float] = []
    raw_by_mode: list[str] = []
    for psm in (3, 6, 7, 11):
        raw = run([
            "tesseract", str(crop), "stdout", "-l", "eng",
            "--psm", str(psm), "-c",
            "tessedit_char_whitelist=0123456789,.",
        ]).stdout
        raw = "".join(raw.split())
        raw_by_mode.append(f"psm{psm}={raw!r}")

        # Require complete, well-formatted figures, not partial tokens.
        if label == "market_cap":
            good = re.fullmatch(r"(?:[0-9]{1,2},[0-9]{3}|[0-9]{4,5})\.[0-9]{3}", raw)
        elif label == "deals":
            good = re.fullmatch(r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]{3,7})", raw)
        else:
            good = re.fullmatch(r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]{5,12})", raw)
        if not good:
            continue
        value = parse_num(raw)
        if value is None or value <= 0:
            continue
        if label == "market_cap" and not (500 <= value < 100_000):
            continue
        values.append(value)

    counts = Counter(values)
    if not counts or max(counts.values()) < 2:
        raise ValueError(
            f"Cannot verify NSE summary {label}/{column} after cell OCR: "
            + ", ".join(raw_by_mode)
        )
    top_votes = max(counts.values())
    winners = [v for v, votes in counts.items() if votes == top_votes]
    if len(winners) != 1:
        raise ValueError(
            f"Conflicting NSE summary OCR readings for {label}/{column}: "
            + ", ".join(raw_by_mode)
        )
    return winners[0]


def parse_summary(page2: Path, tmpdir: Path, source: str, as_of: date) -> dict[str, str]:
    """Extract independently validated NSE daily summary cells.

    Do not silently reuse yesterday's *today* values or reconstruct a missing
    market cap. Existing reconcile_summary_previous() can still correct a
    redundant previous-session field against the stored prior session.
    """
    keys = ["market_cap", "shares", "turnover", "deals"]
    cells = {
        key: {
            col: _read_nse_summary_cell(page2, tmpdir, key, col)
            for col in ("today", "previous")
        }
        for key in keys
    }
    cap = cells["market_cap"]["today"]
    previous_cap = cells["market_cap"]["previous"]
    if not (500 <= cap < 100_000 and 500 <= previous_cap < 100_000):
        raise ValueError(
            f"NSE market capitalization outside safe range: {cap}, {previous_cap}"
        )
    # Catch gross OCR errors without imposing a precise market movement limit.
    if cap < previous_cap / 2 or cap > previous_cap * 2:
        raise ValueError(
            f"Market capitalization change looks implausible: {cap}, {previous_cap}"
        )
    print(
        f"Verified NSE market summary from individual cells: "
        f"cap {cap:,.3f} / {previous_cap:,.3f} KES bn; "
        f"shares {int(cells['shares']['today']):,}; "
        f"turnover {int(cells['turnover']['today']):,}; "
        f"deals {int(cells['deals']['today']):,}."
    )
    return {
        "Date": as_of.isoformat(),
        "Market Capitalization (KES bn)": fmt_number(cap, 3),
        "Previous Market Capitalization (KES bn)": fmt_number(previous_cap, 3),
        "Shares Traded": str(int(cells["shares"]["today"])),
        "Previous Shares Traded": str(int(cells["shares"]["previous"])),
        "Equity Turnover (KES)": str(int(cells["turnover"]["today"])),
        "Previous Equity Turnover (KES)": str(int(cells["turnover"]["previous"])),
        "Total Deals": str(int(cells["deals"]["today"])),
        "Previous Total Deals": str(int(cells["deals"]["previous"])),
        "Source": source,
    }

def validate_date(words: list[OCRWord], as_of: date) -> None:
    text = " ".join(w.text for w in words if w.top < 350)
    expected_month = as_of.strftime("%B").upper()
    if expected_month not in text.upper() or str(as_of.year) not in text:
        raise ValueError(f"PDF header date does not match expected {as_of.isoformat()}")


def validate_rows(rows: list[dict[str, str]]) -> None:
    if len(rows) < MIN_SECURITY_ROWS:
        raise ValueError(f"only {len(rows)} listed-security rows were extracted")
    isins = [row["ISIN"] for row in rows]
    if len(isins) != len(set(isins)):
        raise ValueError("duplicate listed-security ISINs were extracted")
    sectors = {r["Sector"].upper() for r in rows}
    for required in ("BANKING", "TELECOMMUNICATION"):
        if required not in sectors:
            raise ValueError(f"required sector missing from parsed PDF: {required}")
    if not any("SAFARICOM" in r["Security"].upper() for r in rows):
        raise ValueError("Safaricom row was not recovered; refusing to update")

    # A traded row with price highs/lows but no volume means OCR lost data.
    # Do not silently publish a misleading 'most active' ranking.
    missing_volumes = [
        (r.get("Security") or r.get("ISIN") or "unknown")
        for r in rows
        if ((r.get("High") or "").strip() or (r.get("Low") or "").strip())
        and not (r.get("Volume") or "").strip()
    ]
    if missing_volumes:
        raise ValueError("traded securities missing volume: " + ", ".join(missing_volumes))


def read_existing(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


MAX_SECURITY_CONTINUITY_GAP_DAYS = 10

# Confirmed real removals/delistings can be allowed explicitly here.
# Example:
# ALLOWED_MISSING_ISINS_BY_DATE = {
#     "2026-12-01": {"KE0000000000"},
# }
ALLOWED_MISSING_ISINS_BY_DATE: dict[str, set[str]] = {}

_GENERIC_SECURITY_NAME_TOKENS = {
    "PLC", "PLE", "LTD", "LIMITED", "ORD", "ORDINARY", "SHARE", "SHARES"
}


def previous_security_session(as_of: date) -> tuple[date | None, list[dict[str, str]]]:
    # Return the latest stored security rows before as_of.
    by_date: dict[date, list[dict[str, str]]] = {}

    for row in read_existing(PRICES_FILE):
        raw_date = (row.get("Date") or "").strip()
        if not raw_date:
            continue
        try:
            row_date = date.fromisoformat(raw_date)
        except ValueError:
            continue
        if row_date < as_of:
            by_date.setdefault(row_date, []).append(row)

    if not by_date:
        return None, []

    prior_date = max(by_date)
    gap = (as_of - prior_date).days
    if gap > MAX_SECURITY_CONTINUITY_GAP_DAYS:
        print(
            f"Warning: previous stored security session is {prior_date.isoformat()} "
            f"({gap} days before {as_of.isoformat()}); skipping strict ISIN continuity."
        )
        return None, []

    return prior_date, by_date[prior_date]


def allowed_missing_isins(as_of: date) -> set[str]:
    allowed = {
        clean_isin(value)
        for value in ALLOWED_MISSING_ISINS_BY_DATE.get(as_of.isoformat(), set())
        if value
    }

    # One-off emergency override for a confirmed legitimate removal without
    # requiring a code edit. Comma-separated ISINs.
    raw = os.environ.get("NSE_ALLOWED_MISSING_ISINS", "")
    allowed.update(
        clean_isin(value.strip())
        for value in raw.split(",")
        if value.strip()
    )
    return allowed


def security_name_tokens(name: str) -> set[str]:
    return {
        token
        for token in normalized(name).split()
        if token not in _GENERIC_SECURITY_NAME_TOKENS
    }


def security_name_is_degraded(current: str, previous: str) -> bool:
    # Detect obvious OCR truncation without blocking legitimate name changes.
    current_tokens = security_name_tokens(current)
    previous_tokens = security_name_tokens(previous)

    if not current_tokens:
        return True

    # A strict subset catches cases such as:
    # "Plc Ord 1.00" <- "ARMCement Plc Ord 1.00"
    # "Scangroup Plc Ord 1.00" <- "WPP Scangroup Plc Ord 1.00"
    return bool(previous_tokens) and current_tokens < previous_tokens


def reconcile_security_rows(
    primary_rows: list[dict[str, str]],
    recovery_rows: list[dict[str, str]],
    as_of: date,
) -> list[dict[str, str]]:
    # PSM 3 remains authoritative. PSM 11 is used only to recover an ISIN
    # that existed in the previous session but vanished from primary OCR.
    prior_date, previous_rows = previous_security_session(as_of)
    if not previous_rows:
        return primary_rows

    previous_by_isin: dict[str, dict[str, str]] = {}
    for row in previous_rows:
        isin = clean_isin(row.get("ISIN") or "")
        if isin:
            previous_by_isin[isin] = row

    for row in primary_rows:
        row["ISIN"] = clean_isin(row.get("ISIN") or "")

    current_by_isin = {
        row["ISIN"]: row for row in primary_rows if row.get("ISIN")
    }

    # Repair obvious name truncation and sector drift for known ISINs.
    for isin, row in list(current_by_isin.items()):
        previous = previous_by_isin.get(isin)
        if not previous:
            continue

        previous_name = (previous.get("Security") or "").strip()
        current_name = (row.get("Security") or "").strip()

        if previous_name and security_name_is_degraded(current_name, previous_name):
            print(
                f"Repaired degraded security name for {isin}: "
                f"{current_name!r} -> {previous_name!r}"
            )
            row["Security"] = previous_name

        previous_sector = (previous.get("Sector") or "").strip()
        current_sector = (row.get("Sector") or "").strip()
        if previous_sector and current_sector != previous_sector:
            print(
                f"Repaired sector for {isin}: "
                f"{current_sector!r} -> {previous_sector!r}"
            )
            row["Sector"] = previous_sector

    allowed = allowed_missing_isins(as_of)
    previous_isins = set(previous_by_isin)
    current_isins = set(current_by_isin)

    missing = previous_isins - current_isins - allowed

    if missing and recovery_rows:
        recovery_by_isin: dict[str, dict[str, str]] = {}
        for row in recovery_rows:
            isin = clean_isin(row.get("ISIN") or "")
            if isin:
                row["ISIN"] = isin
                recovery_by_isin[isin] = row

        for isin in sorted(missing):
            recovered = recovery_by_isin.get(isin)
            if not recovered:
                continue

            previous = previous_by_isin[isin]
            recovered = dict(recovered)

            # PSM 11 can recover the missing ISIN/price row while losing section
            # headings. Keep previous identity metadata, but retain today's
            # prices/status/volume from the recovery pass.
            recovered["ISIN"] = isin
            recovered["Security"] = previous.get("Security") or recovered.get("Security") or ""
            recovered["Sector"] = previous.get("Sector") or recovered.get("Sector") or ""

            primary_rows.append(recovered)
            current_by_isin[isin] = recovered

            print(
                f"Recovered missing security {isin} "
                f"({recovered['Security']}) with PSM 11."
            )

    current_isins = {
        clean_isin(row.get("ISIN") or "")
        for row in primary_rows
        if row.get("ISIN")
    }
    unresolved = previous_isins - current_isins - allowed

    if unresolved:
        details = ", ".join(
            f"{isin} ({previous_by_isin[isin].get('Security', 'unknown')})"
            for isin in sorted(unresolved)
        )
        raise ValueError(
            f"security continuity check failed against {prior_date.isoformat()}: "
            f"previously listed security rows still missing after PSM 11 recovery: {details}. "
            "If this is a confirmed legitimate delisting/removal, add the ISIN to "
            "ALLOWED_MISSING_ISINS_BY_DATE or NSE_ALLOWED_MISSING_ISINS."
        )

    new_isins = current_isins - previous_isins
    if new_isins:
        current_lookup = {
            clean_isin(row.get("ISIN") or ""): row
            for row in primary_rows
            if row.get("ISIN")
        }
        details = ", ".join(
            f"{isin} ({current_lookup[isin].get('Security', 'unknown')})"
            for isin in sorted(new_isins)
        )
        print(f"New security ISINs detected for {as_of.isoformat()}: {details}")

    return primary_rows


SUMMARY_CARRY_FIELDS = [
    ("Market Capitalization (KES bn)", "Previous Market Capitalization (KES bn)"),
    ("Shares Traded", "Previous Shares Traded"),
    ("Equity Turnover (KES)", "Previous Equity Turnover (KES)"),
    ("Total Deals", "Previous Total Deals"),
]


def previous_weekday(day: date) -> date:
    candidate = day - timedelta(days=1)
    while candidate.weekday() >= 5:
        candidate -= timedelta(days=1)
    return candidate


def reconcile_summary_previous(
    summary: dict[str, str],
    as_of: date,
) -> dict[str, str]:
    """Repair OCR errors in redundant Previous market-summary fields."""
    candidates: list[tuple[date, dict[str, str]]] = []

    for row in read_existing(SUMMARY_FILE):
        raw_date = (row.get("Date") or "").strip()
        if not raw_date:
            continue

        try:
            row_date = date.fromisoformat(raw_date)
        except ValueError:
            continue

        if row_date < as_of:
            candidates.append((row_date, row))

    if not candidates:
        return summary

    prior_date, prior = max(candidates, key=lambda item: item[0])

    # Normal weekday/weekend transition.
    linked = prior_date == previous_weekday(as_of)

    # A holiday can make the gap longer. In that case, only trust the
    # carry-forward relationship when market cap independently confirms it.
    if not linked and 0 < (as_of - prior_date).days <= 7:
        reported_previous_cap = parse_market_cap(
            summary.get("Previous Market Capitalization (KES bn)", "")
        )
        stored_prior_cap = parse_market_cap(
            prior.get("Market Capitalization (KES bn)", "")
        )

        linked = (
            reported_previous_cap is not None
            and stored_prior_cap is not None
            and abs(reported_previous_cap - stored_prior_cap) < 0.0005
        )

    if not linked:
        print(
            f"Warning: could not confirm {prior_date.isoformat()} as the "
            f"previous trading session for {as_of.isoformat()}; "
            "keeping OCR-derived previous values."
        )
        return summary

    repairs = []

    for current_field, previous_field in SUMMARY_CARRY_FIELDS:
        expected = (prior.get(current_field) or "").strip()
        actual = (summary.get(previous_field) or "").strip()

        if expected and actual != expected:
            summary[previous_field] = expected
            repairs.append(f"{previous_field}: {actual} -> {expected}")

    if repairs:
        print(
            f"Repaired market-summary carry-forward values for "
            f"{as_of.isoformat()} from {prior_date.isoformat()}: "
            + "; ".join(repairs)
        )

    return summary


def write_csv_atomic(path: Path, fieldnames: list[str], rows: list[dict[str, str]]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    tmp.replace(path)


def upsert_by_date(path: Path, fieldnames: list[str], new_rows: list[dict[str, str]], day: date) -> None:
    existing = [r for r in read_existing(path) if (r.get("Date") or "") != day.isoformat()]
    combined = existing + new_rows
    if path == PRICES_FILE:
        combined.sort(key=lambda r: ((r.get("Date") or ""), (r.get("Sector") or ""), (r.get("Security") or "")))
    else:
        combined.sort(key=lambda r: ((r.get("Date") or ""), (r.get("Index") or "")))
    write_csv_atomic(path, fieldnames, combined)


def existing_market_dates() -> set[date]:
    dates: set[date] = set()
    for row in read_existing(SUMMARY_FILE):
        raw = (row.get("Date") or "").strip()
        if not raw:
            continue
        try:
            dates.add(date.fromisoformat(raw))
        except ValueError:
            continue
    return dates


def rows_missing_traded_volume(rows: list[dict[str, str]]) -> list[dict[str, str]]:
    """A positive high/low but blank volume indicates likely incomplete OCR."""
    return [
        row for row in rows
        if ((row.get("High") or "").strip() or (row.get("Low") or "").strip())
        and not (row.get("Volume") or "").strip()
    ]


def recover_single_volume_cell(
    isin: str,
    image: Path,
    words: list[OCRWord],
    temp_dir: Path,
) -> int | None:
    """Crop only the right-hand volume cell, then retry at 3x scale.

    This handles single-character share volumes (e.g. three shares) that
    Tesseract may omit from whole-page OCR. No number is invented from prices.
    """
    width, height = image_dimensions(image)
    rows_with_isin: list[tuple[float, list[OCRWord]]] = []
    for line in cluster_lines(words):
        isin_words = [w for w in line if 0.35 * width <= w.left < 0.43 * width]
        line_isin = clean_isin("".join(w.text for w in isin_words))
        if len(line_isin) >= 9 and isin_words:
            y = sum(w.center_y for w in isin_words) / len(isin_words)
            rows_with_isin.append((y, isin_words))

    matches = [(y, ws) for y, ws in rows_with_isin
               if clean_isin("".join(w.text for w in ws)) == isin]
    if len(matches) != 1:
        return None  # Cannot safely locate this security's volume cell.
    center, isin_words = matches[0]
    char_height = sorted(w.height for w in isin_words)[len(isin_words) // 2]
    # Avoid including adjacent rows: NSE rows are tightly spaced.
    nearest = min((abs(y - center) for y, _ in rows_with_isin if abs(y - center) > 1),
                  default=char_height * 3.2)
    half_height = max(9, min(20, int(char_height * 1.3), int(nearest * 0.42)))
    y0 = max(0, int(center - half_height))
    y1 = min(height, int(center + half_height))
    x0 = int(width * 0.835)  # Leave previous-price column outside the crop.
    x1 = int(width * 0.995)
    if y1 <= y0 or x1 <= x0:
        return None

    crop = temp_dir / f"nse-volume-{isin}.png"
    tool = imagemagick_tool()
    run([tool, str(image), "-crop", f"{x1-x0}x{y1-y0}+{x0}+{y0}",
         "+repage", "-resize", "300%", str(crop)])

    candidates: list[int] = []
    for psm in (7, 6):
        raw = run([
            "tesseract", str(crop), "stdout", "-l", "eng",
            "--psm", str(psm), "-c", "tessedit_char_whitelist=0123456789,",
        ]).stdout.strip().replace(" ", "")
        if re.fullmatch(r"[0-9][0-9,]*", raw):
            value = int(raw.replace(",", ""))
            if value > 0:
                candidates.append(value)

    # Disagreements between two OCR modes are unsafe to publish.
    if candidates and len(set(candidates)) == 1:
        return candidates[0]
    return None


def recover_missing_traded_volumes(
    prices: list[dict[str, str]],
    recovery_prices: list[dict[str, str]],
    source_pages: list[tuple[Path, list[OCRWord]]],
    temp_dir: Path,
) -> None:
    """Fill missing volumes, but leave failed/ambiguous rows for validation."""
    missing = rows_missing_traded_volume(prices)
    if not missing:
        return
    by_isin = {
        clean_isin(r.get("ISIN") or ""): r
        for r in recovery_prices if r.get("ISIN")
    }
    for row in missing:
        isin = clean_isin(row.get("ISIN") or "")
        candidate = (by_isin.get(isin) or {}).get("Volume", "").strip()
        value: int | None = int(candidate) if candidate.isdigit() and int(candidate) > 0 else None
        method = "PSM 11"
        if value is None:
            method = "volume-cell OCR"
            for page, words in source_pages:
                value = recover_single_volume_cell(isin, page, words, temp_dir)
                if value is not None:
                    break
        if value is not None:
            row["Volume"] = str(value)
            print(f"Recovered missing trading volume for {row['Security']} ({isin}): "
                  f"{value:,} shares via {method}.")
        else:
            print(f"Warning: unable to recover volume for {row['Security']} "
                  f"({isin}); strict validation will stop this update.")


def process_day(as_of: date, *, quiet_missing: bool = False) -> bool:
    local_pdf = bool(os.environ.get("NSE_PDF_PATH", "").strip())
    if as_of.weekday() >= 5 and not local_pdf:
        if not quiet_missing:
            print(f"{as_of.isoformat()} is a weekend; no update needed.")
        return False

    force = os.environ.get("NSE_FORCE", "").strip().lower() in {"1", "true", "yes"}

    if not local_pdf and as_of in existing_market_dates() and not force:
        if not quiet_missing:
            print(f"NSE dashboard already contains {as_of.isoformat()}; no update needed.")
        return False

    body, source = download_pdf(as_of)
    if body is None:
        if not quiet_missing:
            print(f"No NSE Daily Price List found for {as_of.isoformat()}; keeping existing data.")
        return False
    require_pdf(body)

    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        pdf = tmpdir / "daily-price-list.pdf"
        pdf.write_bytes(body)
        page1, page2 = extract_page_images(pdf, tmpdir)
        page1_ocr = crop_top(page1, tmpdir, "page1-table", 0.88)
        page2_ocr = crop_top(page2, tmpdir, "page2-market", 0.52)
        words1 = tesseract_words(page1_ocr, 3)
        words2 = tesseract_words(page2_ocr, 3)
        validate_date(words1, as_of)

        price_width = 2480
        prices = (
            parse_security_rows(words1, price_width, source, as_of)
            + parse_security_rows(words2, price_width, source, as_of)
        )

        # Use actual detected width when OCR coordinates show a different render size.
        if words1:
            inferred_width = max(w.left + w.width for w in words1)
            if inferred_width > 1500 and not (45 <= len(prices) <= 120):
                price_width = inferred_width
                prices = (
                    parse_security_rows(words1, price_width, source, as_of)
                    + parse_security_rows(words2, price_width, source, as_of)
                )

        # Only pay the cost of the second OCR pass when primary OCR appears to
        # have lost a security that existed in the previous stored session.
        prior_date, prior_rows = previous_security_session(as_of)
        prior_isins = {
            clean_isin(row.get("ISIN") or "")
            for row in prior_rows
            if row.get("ISIN")
        }
        current_isins = {
            clean_isin(row.get("ISIN") or "")
            for row in prices
            if row.get("ISIN")
        }
        missing_primary = (
            prior_isins - current_isins - allowed_missing_isins(as_of)
        )

        # Also retry missing volume values. Even a 1- or 3-share trade is
        # meaningful; Tesseract can miss a single digit in a right-aligned cell.
        missing_volume_primary = rows_missing_traded_volume(prices)
        recovery_prices: list[dict[str, str]] = []
        if missing_primary or missing_volume_primary:
            print(
                f"Primary PSM 3 needs recovery: {len(missing_primary)} missing ISIN(s), "
                f"{len(missing_volume_primary)} missing traded-volume cell(s). "
                "Running PSM 11."
            )
            recovery_words1 = tesseract_words(page1_ocr, 11)
            recovery_words2 = tesseract_words(page2_ocr, 11)
            recovery_prices = (
                parse_security_rows(recovery_words1, price_width, source, as_of)
                + parse_security_rows(recovery_words2, price_width, source, as_of)
            )
        prices = reconcile_security_rows(prices, recovery_prices, as_of)
        # Reconcile ISINs first; recovery may add a previously missing row.
        recover_missing_traded_volumes(
            prices, recovery_prices,
            [(page1_ocr, words1), (page2_ocr, words2)], tmpdir,
        )
        validate_rows(prices)
        indices = parse_indices_with_recovery(words2, page2, tmpdir, source, as_of)
        summary = parse_summary(page2, tmpdir, source, as_of)
        summary = reconcile_summary_previous(summary, as_of)

    # Do not touch any dataset until every component has passed validation.
    upsert_by_date(PRICES_FILE, PRICE_FIELDS, prices, as_of)
    upsert_by_date(INDICES_FILE, INDEX_FIELDS, indices, as_of)
    upsert_by_date(SUMMARY_FILE, SUMMARY_FIELDS, [summary], as_of)
    print(f"NSE dashboard updated for {as_of.isoformat()}: {len(prices)} securities, {len(indices)} indices.")
    return True


def ensure_history(anchor: date, minimum_dates: int) -> tuple[int, int]:
    if minimum_dates <= 1 or os.environ.get("NSE_PDF_PATH", "").strip():
        return 0, len(existing_market_dates())

    dates = existing_market_dates()
    if len(dates) >= minimum_dates:
        return 0, len(dates)

    added = 0
    cursor = anchor
    # Forty-five calendar days normally contains well over 22 NSE trading days.
    # Missing files and holidays are skipped; malformed historical PDFs are logged
    # and skipped without touching the already-valid history.
    floor = anchor - timedelta(days=45)
    while len(dates) < minimum_dates and cursor > floor:
        cursor -= timedelta(days=1)
        if cursor.weekday() >= 5 or cursor in dates:
            continue
        try:
            if process_day(cursor, quiet_missing=True):
                dates.add(cursor)
                added += 1
        except Exception as exc:
            print(f"Backfill skipped {cursor.isoformat()}: {exc}", file=sys.stderr)

    if len(dates) < minimum_dates:
        raise RuntimeError(
            f"NSE history backfill reached {len(dates)} trading dates; "
            f"target was {minimum_dates}."
        )
    return added, len(dates)


def main() -> int:
    override = os.environ.get("NSE_DATE", "").strip()
    as_of = date.fromisoformat(override) if override else datetime.now().astimezone().date()
    raw_minimum = os.environ.get("NSE_MIN_HISTORY_DAYS", "1").strip() or "1"
    try:
        minimum_dates = max(1, int(raw_minimum))
    except ValueError as exc:
        raise ValueError("NSE_MIN_HISTORY_DAYS must be a whole number") from exc

    updated = process_day(as_of)
    backfilled, total_dates = ensure_history(as_of, minimum_dates)

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write("## NSE market dashboard update\n\n")
            f.write(f"- Requested market date: **{as_of.isoformat()}**\n")
            f.write(f"- Latest date processed this run: **{'yes' if updated else 'no'}**\n")
            f.write(f"- Historical dates added: **{backfilled}**\n")
            f.write(f"- Total trading dates stored: **{total_dates}**\n")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise
