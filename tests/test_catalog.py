# SPDX-FileCopyrightText: 2026 Wiro AI
# SPDX-License-Identifier: GPL-3.0-or-later

import json
import pathlib
import subprocess

from tests.fakes import BUNDLED, FakeTransport, bundled_catalog
from wiro_ai import api, catalog, pricing

ROOT = pathlib.Path(__file__).resolve().parents[1]


def client(transport):
    return api.Client(None, user_agent="Wiro-Blender/test", transport=transport)


def tool(owner, project, **extra):
    return {"cleanslugowner": owner, "cleanslugproject": project, "title": project.title(), "categories": [], **extra}


def test_bundled_lists_preferred_first():
    shipped = bundled_catalog()
    assert [row["slug"] for row in shipped.models("3d-generation")][:3] == list(catalog.PREFERRED["3d-generation"])
    assert shipped.models("text-to-image")[0]["slug"] == "google/nano-banana-2-1"
    assert shipped.models("background-removal")[0]["slug"] == "wiro/remove-background"
    for slug in catalog.BUNDLED_SCHEMAS:
        assert shipped.has_schema(slug), slug
    for category, slug in catalog.DEFAULTS.items():
        assert slug in [row["slug"] for row in shipped.models(category)], (category, slug)


def test_hidden_models():
    assert catalog.is_hidden({"slug": "a/qwen-uncensored", "title": "x"})
    assert catalog.is_hidden({"slug": "a/b", "title": "NSFW Image Maker"})
    assert not catalog.is_hidden({"slug": "a/nsfw-detector", "title": "NSFW Detector"})
    assert not catalog.is_hidden({"slug": "microsoft/trellis-2", "title": "Trellis-2"})


def test_summary_and_trim():
    row = catalog.summary_row(
        tool(
            "Microsoft",
            "Trellis-2",
            dynamicprice='[{"inputs": {}, "price": 0.3, "priceMethod": "per-run"}]',
            approximatelycost="0",
            discount="50",
            taskstat={"runcount": 7},
            readme="long readme",
        )
    )
    assert row["discount"] == "50"
    assert row["slug"] == "microsoft/trellis-2" and row["runs"] == 7 and row["price_rows"][0]["price"] == 0.3
    assert catalog.summary_row({"title": "no slug"}) == {}
    trimmed = catalog.trim_tool(
        tool("a", "b", readme="x", parameters=json.dumps([{"items": [{"id": "p", "type": "text", "class": "is-12"}]}]))
    )
    assert "readme" not in trimmed
    assert trimmed["parameters"] == [{"items": [{"id": "p", "type": "text"}]}]
    files = {"id": "f", "type": "combinefileinput", "maxinputlength": 3, "maxinput" + "lenght": 3}
    trimmed = catalog.trim_tool(tool("a", "b", parameters=[{"items": [files]}]))
    assert trimmed["parameters"] == [{"items": [{"id": "f", "type": "combinefileinput", "maxinputlength": 3}]}]


def test_refresh_store_and_cache(tmp_path):
    cache = tmp_path / "cache" / "catalog.json"
    live = catalog.Catalog(str(BUNDLED), str(cache))
    version = live.version
    transport = FakeTransport(tools={"3d-generation": [tool("meshy", "meshy-6"), tool("microsoft", "trellis-2")]})
    live.refresh(client(transport), ["3d-generation"])
    request = transport.requests[0]
    assert "x-api-key" not in request["headers"], "the catalog is read without the key"
    assert json.loads(request["body"])["categories"] == ["3d-generation"]
    assert live.version > version
    slugs = [row["slug"] for row in live.models("3d-generation")]
    assert slugs[0] == "microsoft/trellis-2" and "meshy/meshy-6" in slugs
    assert not live.stale("3d-generation") and live.stale("text-to-image")
    reloaded = catalog.Catalog(str(BUNDLED), str(cache))
    assert "meshy/meshy-6" in [row["slug"] for row in reloaded.models("3d-generation")]


def test_kept_prices_follow_the_lists(tmp_path):
    # The settings of these models ship with the add-on and are not read again.
    cache = tmp_path / "catalog.json"
    live = catalog.Catalog(str(BUNDLED), str(cache))
    flare, nano = live.schema("openai/gpt-image-2-6-flare"), live.schema("google/nano-banana-2-1")
    rows = [{"inputs": {}, "price": 9.5, "priceMethod": "per-output-file", "priceInput": 0.25}]
    listed = [
        tool("openai", "gpt-image-2-6-flare", dynamicprice=rows),
        tool("google", "nano-banana-2-1"),
        tool("acme", "painter", dynamicprice=rows),
    ]
    live.refresh(client(FakeTransport(tools={"image-editing": listed})), ["image-editing"])
    for each in (live, catalog.Catalog(str(BUNDLED), str(cache))):
        after = each.schema("openai/gpt-image-2-6-flare")
        assert after.price_rows == rows and after.params == flare.params
        assert each.schema("google/nano-banana-2-1").price_rows == nano.price_rows, "a list row without prices"
        assert not each.has_schema("acme/painter"), "a list brings no settings"


def test_a_discount_follows_the_lists(tmp_path):
    cache = tmp_path / "catalog.json"
    live = catalog.Catalog(str(BUNDLED), str(cache))
    rows = [{"inputs": {}, "price": 0.4, "priceMethod": "per-run"}]

    def listed(discount):
        tools = [tool("openai", "gpt-image-2-6-flare", dynamicprice=rows, discount=discount)]
        tools += [tool("acme", "painter", dynamicprice=rows, discount=discount)]
        live.refresh(client(FakeTransport(tools={"image-editing": tools})), ["image-editing"])
        return live, catalog.Catalog(str(BUNDLED), str(cache))

    for each in listed("50"):
        assert pricing.quote(each.schema("openai/gpt-image-2-6-flare"), {}).label == "$0.20"
        assert each.price_label("openai/gpt-image-2-6-flare") == "$0.20 per run"
        assert each.price_label("acme/painter") == "$0.20 per run", "a model with no kept settings"
    for each in listed("0"):
        assert pricing.quote(each.schema("openai/gpt-image-2-6-flare"), {}).label == "$0.40", "the discount ended"
        assert each.price_label("openai/gpt-image-2-6-flare") == each.price_label("acme/painter") == "$0.40 per run"


def test_prices_of_a_model_outside_the_lists_are_renewed(tmp_path, monkeypatch):
    cache = tmp_path / "catalog.json"
    rows = [{"inputs": {}, "price": 0.4, "priceMethod": "per-run"}]
    prompt = [{"items": [{"id": "prompt", "type": "textarea"}]}]
    live = catalog.Catalog(str(BUNDLED), str(cache))

    def read(**extra):
        voice = tool("acme", "voice", dynamicprice=rows, parameters=prompt, **extra)
        return client(FakeTransport(tools={"acme/voice": voice, "": [voice]}))

    def kept():
        """The model's settings, its price and whether it is old, in this session and in the next one."""
        both = [live, catalog.Catalog(str(BUNDLED), str(cache))]
        models = [(each.schema("acme/voice"), each.outdated("acme/voice")) for each in both]
        assert models[0][1] == models[1][1]
        return [(len(m.params), pricing.quote(m, {}).label) for m, _ in models], models[0][1]

    live.fetch_schema(read(discount="100"), "acme/voice")
    assert kept() == ([(1, "Free")] * 2, False)
    monkeypatch.setattr(catalog.time, "time", lambda: 4e9)
    assert kept() == ([(1, "Free")] * 2, True)
    prompt = []
    live.fetch_schema(read(discount=None), "acme/voice")
    assert kept() == ([(1, "$0.40")] * 2, False), "the discount ended, and the settings its form has stay"
    assert not live.outdated("google/nano-banana-2-1"), "a model in the lists follows them"
    live.search(read(discount="50"), "voice")
    assert pricing.quote(live.schema("acme/voice"), {}).label == "$0.20", "a search brings the price too"
    # A cache of 1.1.5 does not say when it read a price.
    payload = json.loads(cache.read_text())
    del payload["priced_at"]
    cache.write_text(json.dumps(payload))
    assert catalog.Catalog(str(BUNDLED), str(cache)).outdated("acme/voice")


def test_a_cache_of_another_format_is_not_read(tmp_path):
    # A cache written before the price method ids were renamed has no format. Format 2 keeps
    # the file limit under its misspelled name. Format 3 has old prices beside fresh lists.
    cache = tmp_path / "catalog.json"
    rows = [{"slug": "old/model", "price_rows": [{"inputs": {}, "price": 0.3, "priceMethod": "old-id"}]}]
    for stamp in ({}, {"format": 2}, {"format": 3}):
        payload = {**stamp, "categories": {"3d-generation": rows}, "listed_at": {"3d-generation": 1e12}}
        cache.write_text(json.dumps(payload))
        live = catalog.Catalog(str(BUNDLED), str(cache))
        assert "old/model" not in [row["slug"] for row in live.models("3d-generation")], stamp
        assert live.stale("3d-generation"), "the lists refresh at once"


def test_bundled_copy_names_known_price_methods():
    known = {
        "per-run", "per-run-second", "per-output-file", "per-total-token", "per-output-megapixel",
        "per-input-character", "per-input-audio-second", "per-input-video-second", "per-output-video-second",
        "per-realtime-turn", "reported-price",
    }  # fmt: skip
    data = json.loads(BUNDLED.read_text(encoding="utf-8"))
    rows = [r for listed in data["categories"].values() for row in listed for r in row.get("price_rows") or []]
    rows += [r for tool in data["schemas"].values() for r in tool.get("dynamicprice") or []]
    assert rows and {r["priceMethod"] for r in rows} <= known


def test_no_misspelled_maxinputlength():
    # Wiro's catalog names the file limit maxinputlength; no tracked file may bring back the old misspelling.
    needle = ("maxinput" + "lenght").encode()
    names = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, text=True, check=True).stdout
    paths = [ROOT / name for name in names.split("\0") if name]
    found = [str(path.relative_to(ROOT)) for path in paths if path.is_file() and needle in path.read_bytes().lower()]
    assert not found, f"the misspelled file limit name is back in {found}"


def test_fetch_schema(tmp_path):
    detail = tool("meshy", "meshy-6", parameters=[{"items": [{"id": "inputImage", "type": "combinefileinput"}]}])
    live = catalog.Catalog("", str(tmp_path / "c.json"))
    parsed = live.fetch_schema(client(FakeTransport(tools={"meshy/meshy-6": detail})), "meshy/meshy-6")
    assert parsed.image_param().id == "inputImage" and live.has_schema("meshy/meshy-6")
    try:
        live.fetch_schema(client(FakeTransport()), "nobody/nothing")
    except ValueError as exc:
        assert "no model" in str(exc)
    else:
        raise AssertionError("expected an error")


def test_search_skips_live_models():
    rows = [
        tool("a", "image-model", categories=["text-to-image"]),
        tool("b", "voice", dynamicprice=[{"inputs": {}, "price": 0, "priceMethod": "per-realtime-turn"}]),
        tool("c", "chat-uncensored"),
    ]
    transport = FakeTransport(tools={"": rows})
    found = bundled_catalog().search(client(transport), "model")
    assert [row["slug"] for row in found] == ["a/image-model"]
    assert json.loads(transport.requests[0]["body"])["search"] == "model"


def test_context_values_and_framing():
    shipped = bundled_catalog()
    nano = shipped.schema("google/nano-banana-2-1")
    assert catalog.context_values(nano, "3d") == {"aspectRatio": "1:1", "outputFormat": "png"}
    flare = shipped.schema("openai/gpt-image-2-6-flare")
    values = catalog.context_values(flare, "3d")
    assert values["background"] == "transparent" and values["ratio"] == "1:1" and values["quality"] == "medium"
    assert "background" not in catalog.context_values(flare, "texture")
    assert catalog.framed_prompt("mossy stone", "texture").startswith("mossy stone. A seamless, tileable texture")
    assert "transparent background" in catalog.framed_prompt("a lamp", "3d", transparent=True)
    assert catalog.short_name("microsoft/trellis-2") == "Trellis-2"
    assert catalog.short_name("meshy/meshy-6") == "meshy-6"
