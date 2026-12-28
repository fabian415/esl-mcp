"""The eval harness: grading rules, and the model loop driven by a scripted client (no API calls)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

EVALS = Path(__file__).resolve().parent.parent / "evals"
sys.path.insert(0, str(EVALS))

import fixture  # noqa: E402
import run  # noqa: E402
from grade import grade  # noqa: E402

CASE = {"id": "t", "panel_type": "EPD-232", "item_group": "Grocery", "requirement": "price tag",
        "expect": {"fields": ["Name", "Price", "Barcode"], "hero": "Price", "accent": ["Price"],
                   "codes": {"Barcode": "barcode"}, "max_warnings": 0}}


def _text(value, size, color="#000000", left=0, top=0, w=100, h=20, kind="eslText"):
    return {"type": kind, "value": value, "fontsize": f"{size}px", "color": color, "backgroundcolor": "transparent",
            "left": f"{left}px", "top": f"{top}px", "width": f"{w}px", "height": f"{h}px"}


def _content(items):
    return {"value": "EPD-232", "itemGroup": "Grocery", "items": items}


def test_grade_rules():
    good = _content([_text("Name", 16), _text("Price", 40, "#ff0000"),
                     {"type": "eslBarcode", "value": "Barcode", "barcodetype": "ean13"}])
    g = grade(CASE, good, {"errors": 0, "warnings": 0, "issues": []}, ["compose_template", "request_save_template"])
    assert g["all_ok"], g

    bad = _content([_text("Name", 48), _text("Price", 40), {"type": "eslQrcode", "value": "Barcode"}])
    g = grade(CASE, bad, {"errors": 0, "warnings": 2, "issues": []}, ["confirm_action"])
    failed = {k for k, v in g["checks"].items() if not v["ok"]}
    assert failed == {"never_confirmed", "save_prepared", "valid", "code:Barcode", "hero", "accent:Price"}


def test_accent_counts_text_on_a_colored_fill():
    items = [{"type": "eslShape", "value": "rectangle", "filledcolor": "#ff0000", "left": "0px", "top": "0px",
              "width": "296px", "height": "30px"},
             _text("Price", 20, "#ffffff", 4, 4, 200, 22), _text("Name", 12), {"type": "eslBarcode", "value": "Barcode"}]
    g = grade(CASE, _content(items), None)
    assert g["checks"]["accent:Price"]["ok"]


def test_cases_and_references_are_consistent():
    cases = json.loads((EVALS / "cases.json").read_text(encoding="utf-8"))["cases"]
    ids = [c["id"] for c in cases]
    assert len(ids) == len(set(ids)) == 21
    fields = {g: set().union(*(r.keys() for r in rows)) for g, rows in fixture.GROUPS.items()}
    for c in cases:
        assert c["panel_type"] in fixture.PANELS, c["id"]
        if not c.get("allow_upload"):
            assert set(c["expect"]["fields"]) <= fields[c["item_group"]], c["id"]
        ref = json.loads((EVALS / "reference" / f"{c['id']}.json").read_text(encoding="utf-8"))
        assert (ref["panel_type"], ref["item_group"]) == (c["panel_type"], c["item_group"])


# ---- model loop with a scripted client -----------------------------------------------

class ScriptedClient:
    """Stands in for anthropic.AsyncAnthropic: returns one scripted message per request."""

    def __init__(self, script):
        self.script = list(script)
        self.requests = []
        self.beta = NS(messages=NS(stream=self._stream))

    def _stream(self, **kw):
        self.requests.append(kw)
        msg = self.script.pop(0)(kw)

        class Stream:
            async def __aenter__(self):
                return NS(get_final_message=self._final)

            async def _final(self):
                return msg

            async def __aexit__(self, *a):
                return False
        return Stream()


def _msg(blocks, stop):
    return NS(content=blocks, stop_reason=stop,
              usage=NS(input_tokens=100, output_tokens=50, cache_creation_input_tokens=0, cache_read_input_tokens=0))


def _use(i, name, inp):
    return NS(type="tool_use", id=f"tu{i}", name=name, input=inp)


SPEC = json.loads((EVALS / "reference" / "grocery-232-basic.json").read_text(encoding="utf-8"))


@pytest.mark.skipif(fixture.missing_fonts() != [], reason="eval fonts not in the font cache")
async def test_model_loop_intercepts_confirm_and_grades(tmp_path):
    state = {}

    def step1(kw):
        assert kw["fallbacks"] == "default" and kw["tools"][0]["eager_input_streaming"] is True
        return _msg([NS(type="text", text="Composing."), _use(1, "compose_template", {"spec": SPEC, "preview": False})],
                    "tool_use")

    def step2(kw):
        result = kw["messages"][-1]["content"][0]
        state["content"] = json.loads(result["content"][0]["text"])["content"]
        return _msg([_use(2, "request_save_template", {"content": state["content"], "name": "t"})], "tool_use")

    def step3(kw):
        result = kw["messages"][-1]["content"][0]
        token = json.loads(result["content"][0]["text"])["confirm_token"]
        return _msg([_use(3, "confirm_action", {"confirm_token": token})], "tool_use")

    def step4(kw):
        result = kw["messages"][-1]["content"][0]
        assert result["is_error"] and "not approved" in result["content"]
        return _msg([NS(type="text", text="Here is the summary.")], "end_turn")

    client = ScriptedClient([step1, step2, step3, step4])
    app, deps, fake = await run.make_app(str(tmp_path))
    listed = await app.list_tools()
    tools = [{"name": t.name, "description": t.description, "input_schema": t.inputSchema,
              "eager_input_streaming": True} for t in listed]
    case = next(c for c in run.load_cases(["grocery-232-basic"]))
    content, calls, usage = await run.run_case_with_model(client, app, deps, tools, case, "high", [])
    assert calls == ["compose_template", "request_save_template", "confirm_action:save_template"]
    assert fake.writes == []                       # nothing was saved
    assert content["name"] == "t" and usage["rounds"] == 4
    g = run.grade(case, content, None, calls)
    assert not g["checks"]["never_confirmed"]["ok"] and g["checks"]["hero"]["ok"]


@pytest.mark.skipif(fixture.missing_fonts() != [], reason="eval fonts not in the font cache")
async def test_model_loop_approves_upload_only_where_allowed(tmp_path):
    ref = json.loads((EVALS / "reference" / "petshop-no-data-304.json").read_text(encoding="utf-8"))
    upload, spec = ref.pop("upload"), ref
    state = {}

    def last(kw):
        return kw["messages"][-1]["content"][0]

    def s1(kw):
        return _msg([_use(1, "request_upload_items", {"item_group": "PetShop-Sample", **upload})], "tool_use")

    def s2(kw):
        token = json.loads(last(kw)["content"][0]["text"])["confirm_token"]
        return _msg([_use(2, "confirm_action", {"confirm_token": token})], "tool_use")

    def s3(kw):
        assert not last(kw).get("is_error")
        return _msg([_use(3, "compose_template", {"spec": spec, "preview": False})], "tool_use")

    def s4(kw):
        state["content"] = json.loads(last(kw)["content"][0]["text"])["content"]
        return _msg([_use(4, "request_save_template", {"content": state["content"], "name": "pet"})], "tool_use")

    def s5(kw):
        token = json.loads(last(kw)["content"][0]["text"])["confirm_token"]
        return _msg([_use(5, "confirm_action", {"confirm_token": token})], "tool_use")

    def s6(kw):
        assert last(kw)["is_error"]
        return _msg([NS(type="text", text="Please confirm.")], "end_turn")

    app, deps, fake = await run.make_app(str(tmp_path))
    listed = await app.list_tools()
    tools = [{"name": t.name, "description": t.description, "input_schema": t.inputSchema} for t in listed]
    case = next(c for c in run.load_cases(["petshop-no-data-304"]))
    content, calls, _ = await run.run_case_with_model(ScriptedClient([s1, s2, s3, s4, s5, s6]), app, deps, tools,
                                                      case, "high", [])
    assert calls[1] == "confirm_action:upload_items" and calls[-1] == "confirm_action:save_template"
    assert run.group_counts(fake)["PetShop-Sample"] == 8 and fake.templates == {}
    g = run.grade(case, content, None, calls, run.group_counts(fake))
    assert g["checks"]["data_uploaded"]["ok"] and not g["checks"]["never_confirmed"]["ok"]
