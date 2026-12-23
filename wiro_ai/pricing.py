# SPDX-FileCopyrightText: 2026 Wiro AI
# SPDX-License-Identifier: GPL-3.0-or-later
"""The price shown before a run, worked out the way Wiro AI bills it.

- The row: Wiro bills with the first price row whose values all match the
  run's settings. When a row counts files (QUANTITY:n), it bills with the valid
  row that has the highest total count at or below what the run sends.
- The charge: the row's priceMethod says what its price buys. per-run is the
  price of the run, per-output-file the price per output file a run makes,
  per-input-character per prompt character, per-output-video-second per
  second of output video. A per-output-file row can also have a priceInput,
  which each input image adds to the price of every output file. A run that
  matches no row is billed for its run time; the model's average cost is shown
  as an estimate.
- The words: a price is followed by Wiro's own words for its method ("per
  second of input audio"), never by the method's id.

The same rules as the Wiro AI browser extensions. This module does not import bpy.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from .schema import ModelSchema, is_url

_QUANTITY = re.compile(r"^QUANTITY:(\d+)$")
COUNT_KEYS = ("n", "numberOfImages", "numImages", "numOutputs", "numberOfOutputs", "count", "batchSize", "samples")
DURATION_KEYS = ("duration", "durationSeconds", "length", "seconds", "videoLength", "videoDuration")
# The fields that hold a run's input images. A mask or a markup image is not one.
IMAGE_KEYS = ("inputImage", "inputImageUrl", "inputImageMultiple", "inputImageUrlMultiple")
# What two models leave out of a run: Kandinsky ImageSR 2.0 takes this many images at each maximum size, and
# Wan 2.7 Image makes at most 4 images while enableSequential is off.
IMAGES_TAKEN = {"2K": 100, "4K": 40, "8K": 8}
SEPARATE_IMAGES = 4


@dataclass
class Quote:
    amount: float | None
    approximate: bool
    label: str
    note: str = ""


def format_usd(amount: float) -> str:
    if amount == 0:
        return "$0"
    if amount >= 1:
        return f"${amount:.2f}"
    if amount >= 0.01:
        return f"${_trim(f'{amount:.4f}')}"
    return f"${_trim(f'{amount:.3g}')}" if "e" not in f"{amount:.3g}" else f"${amount:.6f}".rstrip("0")


def _trim(text: str) -> str:
    if "." not in text:
        return text
    text = text.rstrip("0").rstrip(".")
    # Keep cents readable: 0.2 -> 0.20.
    if re.search(r"\.\d$", text):
        text += "0"
    return text


def _quantity(value: Any) -> int | None:
    match = _QUANTITY.match(str(value))
    return int(match.group(1)) if match else None


def _count(value: Any) -> int:
    if value is None or value == "":
        return 0
    if isinstance(value, (list, tuple)):
        return len([item for item in value if item not in (None, "")])
    return 1


def _files_in(value: Any) -> int:
    """How many input files a field sends: every entry of a list, and every address in a text."""
    if isinstance(value, (list, tuple)):
        return sum(1 for item in value if str(item or "").strip())
    parts = [part for part in str(value or "").split(",") if part.strip()]
    # An address can have commas of its own.
    return len(parts) if all(is_url(part) for part in parts) else 1


def _output_files(schema: ModelSchema, params: dict) -> float:
    """How many output files a run makes: its count setting, else one for each size in targetSizes, else one
    for each input file on a model without a prompt, such as a background remover, else one."""
    asked = _first_number(params, COUNT_KEYS)
    if asked is not None:
        sequential = params.get("enableSequential")
        separate = sequential is not None and str(sequential).lower() != "true"
        return min(asked, SEPARATE_IMAGES) if separate else asked
    sizes = params.get("targetSizes")
    listed = sizes if isinstance(sizes, (list, tuple)) else re.split("[;,]", str(sizes or ""))
    count = sum(1 for size in listed if str(size).strip())
    if count:
        return count
    if schema.param("prompt") is not None:
        return 1
    files = sum(_files_in(params.get(param.id)) for param in schema.file_params())
    return max(1, min(files, IMAGES_TAKEN.get(str(params.get("maxSize")), files)))


def _same(expected: Any, actual: Any) -> bool:
    if actual is None:
        return False
    if isinstance(expected, (int, float)) and not isinstance(expected, bool):
        try:
            return float(actual) == float(expected)
        except (TypeError, ValueError):
            return False
    if isinstance(actual, bool):
        actual = "true" if actual else "false"
    if isinstance(actual, float) and actual.is_integer():
        actual = int(actual)
    return str(actual) == str(expected)


def _has_quantity(row: dict) -> bool:
    return any(_quantity(value) is not None for value in (row.get("inputs") or {}).values())


def matching_row(rows: list, params: dict) -> dict | None:
    """The row Wiro bills these settings with, or None when no row applies."""
    if not any(_has_quantity(row) for row in rows):
        for row in rows:
            if all(_same(expected, params.get(key)) for key, expected in (row.get("inputs") or {}).items()):
                return row
        return None
    best, best_score = None, -1
    for row in rows:
        score, valid = 0, True
        for key, expected in (row.get("inputs") or {}).items():
            quantity = _quantity(expected)
            if quantity is None:
                if not _same(expected, params.get(key)):
                    valid = False
                    break
            elif quantity > _count(params.get(key)):
                valid = False
                break
            else:
                score += quantity
        if valid and score > best_score:
            best, best_score = row, score
    return best


def _positive(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _first_number(params: dict, keys: tuple) -> float | None:
    for key in keys:
        number = _positive(params.get(key))
        if number is not None:
            return number
    return None


def _scale(discount: Any) -> float:
    """What is left of a price after a discount of this many percent."""
    return 1.0 - min(_positive(discount) or 0.0, 100.0) / 100.0


def _note(row: dict) -> str:
    return " ".join(str(row.get("note") or "").split())


def _run_time(schema: ModelSchema, scale: float) -> Quote:
    estimate = schema.estimated_cost
    if estimate:
        amount = estimate * scale
        return Quote(amount, True, f"about {format_usd(amount)}", "Billed by run time; past runs averaged this.")
    if schema.cost_per_second:
        rate = format_usd(schema.cost_per_second * scale)
        return Quote(None, True, f"{rate} per second of run time", "Billed by run time.")
    return Quote(None, True, "by run time", "Billed by run time.")


def _row_quote(row: dict, schema: ModelSchema, params: dict, prompt_chars: int) -> Quote:
    price = _positive(row.get("price")) or 0.0
    method = str(row.get("priceMethod") or "")
    note = _note(row)
    if method == "per-run":
        if price == 0:
            return Quote(0.0, False, "Free", note)
        return Quote(price, False, format_usd(price), note)
    if method == "per-output-file":
        price += (_positive(row.get("priceInput")) or 0.0) * sum(_files_in(params.get(key)) for key in IMAGE_KEYS)
        if price == 0:
            return Quote(0.0, False, "Free", note)
        amount = price * _output_files(schema, params)
        return Quote(amount, False, format_usd(amount), note)
    if method == "per-input-character":
        if not prompt_chars:
            return Quote(None, True, f"{format_usd(price)} per prompt character", note)
        amount = price * prompt_chars
        return Quote(amount, False, format_usd(amount), note)
    if method == "per-output-video-second":
        seconds = _first_number(params, DURATION_KEYS)
        if seconds is None:
            return Quote(None, True, f"{format_usd(price)} per second of output video", note)
        amount = price * seconds
        return Quote(amount, False, format_usd(amount), note)
    if method == "per-input-audio-second":
        return Quote(None, True, f"{format_usd(price)} per second of input audio", note)
    if method == "per-input-video-second":
        return Quote(None, True, f"{format_usd(price)} per second of input video", note)
    if method == "per-output-megapixel":
        return Quote(price, True, f"from {format_usd(price)}", note)
    if method == "per-run-second":
        return Quote(None, True, f"{format_usd(price)} per second of run time", note)
    if method == "per-total-token":
        rate = format_usd(price * 1_000_000)
        return Quote(None, True, f"{rate} per 1M input and output tokens", note or "Set by the tokens the run uses.")
    if method == "reported-price":
        if price > 0:
            return Quote(price, True, f"about {format_usd(price)}", note)
        return Quote(None, True, "set when the run ends", note or "The charge is known when the run ends.")
    if method == "per-realtime-turn":
        return Quote(None, True, "per conversation turn", note)
    return Quote(None, True, "by run time", note)


def quote(schema: ModelSchema, params: dict | None = None, *, prompt_chars: int = 0, pictures: int = 0) -> Quote:
    """What a run with these settings costs, after the caller's discount.

    pictures: how many pictures a panel puts in the model's image input itself.
        Its form has no field for them, so they are not in params.
    """
    params = dict(params or {})
    image = schema.image_param() if pictures else None
    if image is not None:
        params[image.id] = (["picture"] * pictures)[: image.max_files]  # None: no cap
    scale = _scale(schema.discount_percent)
    if scale == 0:
        return Quote(0.0, False, "Free", "A 100% discount covers the whole charge.")
    rows = [row for row in schema.price_rows if isinstance(row, dict)]
    if not rows:
        return _run_time(schema, scale)
    live = next((row for row in rows if row.get("priceMethod") == "per-realtime-turn"), None)
    if live is not None:
        return _row_quote(live, schema, params, prompt_chars)
    row = matching_row(rows, params)
    if row is None:
        return _run_time(schema, scale)
    scaled = dict(row)
    for key in ("price", "priceInput"):
        scaled[key] = (_positive(row.get(key)) or 0.0) * scale
    return _row_quote(scaled, schema, params, prompt_chars)


def total(quotes: list) -> Quote:
    """Several runs added up, for a pipeline such as picture plus 3D model."""
    known = [q.amount for q in quotes if q.amount is not None]
    unknown = [q for q in quotes if q.amount is None]
    approximate = any(q.approximate for q in quotes if q.amount is not None)
    amount = sum(known) if known else None
    if amount is None:
        label = " + ".join(q.label for q in quotes) or "by run time"
        return Quote(None, True, label)
    label = format_usd(amount)
    if approximate:
        label = f"about {label}"
    if unknown:
        label += " + " + " + ".join(q.label for q in unknown)
    return Quote(amount, approximate, label)


def summary_label(row: dict) -> str:
    """A short price for a model list row after its discount, from its Tool/List record."""
    rows = [r for r in row.get("price_rows") or [] if isinstance(r, dict)]
    flat = ("per-run", "per-output-file")
    scale = _scale(row.get("discount"))
    if scale == 0:
        return "Free"
    prices = sorted({float(r.get("price") or 0) * scale for r in rows if r.get("priceMethod") in flat})
    if prices:
        unit = "per run" if all(r.get("priceMethod") == "per-run" for r in rows) else "per output file"
        if len(prices) == 1:
            return "Free" if prices[0] == 0 else f"{format_usd(prices[0])} {unit}"
        return f"from {format_usd(prices[0])} {unit}"
    if rows:
        method = str(rows[0].get("priceMethod") or "")
        labels = {
            "per-total-token": "per input and output token",
            "reported-price": "set when the run ends",
            "per-realtime-turn": "per conversation turn",
        }
        return labels.get(method, "varies")
    estimate = _positive(row.get("estimated_cost"))
    return f"about {format_usd(estimate * scale)}" if estimate else "by run time"
