"""Uploading sample item data: request_upload_items -> confirm_action, against the fake server."""

from __future__ import annotations

import json

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from esl_mcp.items_tools import check_group_name, ean_ok, fix_check_digit


def _json(res) -> dict:
    return json.loads((res[0] if isinstance(res, tuple) else res)[0].text)


def rows(n=3, prefix="DEMO", **extra):
    out = []
    for i in range(n):
        r = {"Code": f"{prefix}-{i + 1:03d}", "Name": f"商品 {i + 1}", "Price": str(99 + i), "Barcode": f"47100010000{i}"}
        r.update(extra)
        out.append(r)
    return out


async def request(app, group, items, **kw):
    return _json(await app.call_tool("request_upload_items", {"item_group": group, "items": items, **kw}))


async def confirm(app, token):
    return _json(await app.call_tool("confirm_action", {"confirm_token": token}))


def group_items(fake, group):
    return [i for i in fake.items if i["name"] == group]


async def test_new_group_two_steps(app, fake):
    req = await request(app, "Sample Grocery", rows(), fix_check_digits=["Barcode"])
    assert fake.writes == [] and "ONLY after the user explicitly agrees" in req["instruction"]
    s = req["summary"]
    assert s["action"] == "Create a new item group" and s["items"] == 3 and s["code_field"] == "Code"
    assert s["check_digits_fixed"][0] == "items[0].Barcode: 471000100000 -> 4710001000003"
    res = await confirm(app, req["confirm_token"])
    assert res["uploaded"] and res["stored_unchanged"] and res["items_stored"] == 3
    stored = group_items(fake, "Sample Grocery")
    assert [i["code"] for i in stored] == ["DEMO-001", "DEMO-002", "DEMO-003"]
    assert json.loads(stored[0]["content"])["Barcode"] == "4710001000003"
    assert ean_ok(json.loads(stored[2]["content"])["Barcode"])
    groups = _json(await app.call_tool("list_item_groups", {}))
    assert "Sample Grocery" in [g["item_group"] for g in groups["item_groups"]]


async def test_existing_group_is_not_replaced_by_default(app, fake):
    with pytest.raises(ToolError, match="already has 3 item"):
        await request(app, "Demo", rows())
    with pytest.raises(ToolError, match="turned off"):
        await request(app, "Demo", rows(), replace=True)


async def test_codes_must_be_unique_server_wide(app, fake):
    with pytest.raises(ToolError, match=r"already used by another group: D-100 \(Demo\)"):
        await request(app, "New", rows(1, prefix="X") + [{"Code": "D-100", "Name": "n", "Price": "1", "Barcode": ""}])
    with pytest.raises(ToolError, match="repeated"):
        await request(app, "New", rows(2) + rows(1))


async def test_every_item_needs_every_field(app, fake):
    items = rows(2)
    del items[1]["Price"]
    with pytest.raises(ToolError, match="missing \\['Price'\\]"):
        await request(app, "New", items)
    with pytest.raises(ToolError, match="not dict"):
        await request(app, "New", [{"Code": "A", "Spec": {"w": 1}}])


async def test_warnings_for_floats_bad_ean_and_missing_pictures(app, fake):
    items = [{"Code": f"P-{i}", "Barcode": "4710088412349", "Weight": 6.0, "Image": "nope.png"} for i in range(3)]
    req = await request(app, "Pics", items)
    w = " | ".join(req["warnings"])
    assert "shows it as 6.0" in w and "wrong check digit" in w and "not in the gallery" in w


def test_check_digits():
    assert fix_check_digit("903110") [1]                         # 6 digits: not a code
    assert fix_check_digit("9031101") == ("90311017", None)     # EAN-8 body
    assert fix_check_digit("03600029145") == ("036000291452", None)  # UPC-A body
    assert fix_check_digit("4710088412340") == ("4710088412348", None)
    assert fix_check_digit("4710088412348") == (None, None)
    assert fix_check_digit("47A") == (None, "'47A' is not all digits")


@pytest.mark.parametrize("name", ["", "a/b", "x" * 101, "50%"])
def test_bad_group_names(name):
    with pytest.raises(ValueError):
        check_group_name(name)


async def test_group_created_meanwhile(app, fake):
    req = await request(app, "Race", rows())
    fake.items.append({"iid": 999, "code": "R-1", "name": "Race", "location": "", "aid": 1, "content": "{}"})
    with pytest.raises(ToolError, match="in the meantime"):
        await confirm(app, req["confirm_token"])
    assert fake.writes == []


# ---- replacing an existing group (ESL_WRITE=update) ----------------------------------

@pytest.mark.parametrize("write_mode", ["update"])
async def test_replace_lists_what_is_lost(app, fake, write_mode):
    fake.templates[1]["content"]["itemGroup"] = "Demo"   # 'Good' uses Part No, Desc, Amount, Url
    req = await request(app, "Demo", rows(), replace=True)
    s = req["summary"]
    assert s["action"].startswith("Replace ALL") and s["deletes"]["items"] == 3
    assert s["labels_bound_to_its_items"] == 1 and "Good" in s["templates_using_it"]
    w = " | ".join(req["warnings"])
    assert "1 label(s) are bound to item codes" in w and "will no longer render" in w
    res = await confirm(app, req["confirm_token"])
    assert res["uploaded"] and [i["code"] for i in group_items(fake, "Demo")] == ["DEMO-001", "DEMO-002", "DEMO-003"]


@pytest.mark.parametrize("write_mode", ["update"])
async def test_failed_replace_restores_the_old_items(app, fake, write_mode):
    req = await request(app, "Demo", rows(prefix="Z"), replace=True)
    before = [i["code"] for i in group_items(fake, "Demo")]
    # Another group takes one of the new codes after the request: the server deletes Demo, then fails.
    fake.items.append({"iid": 998, "code": "Z-002", "name": "Other", "location": "", "aid": 1, "content": "{}"})
    with pytest.raises(ToolError, match="taken by another group"):
        await confirm(app, req["confirm_token"])
    assert [i["code"] for i in group_items(fake, "Demo")] == before   # refused before writing

    req = await request(app, "Demo", rows(prefix="Y"), replace=True)
    real = fake._replace_group
    calls = []

    def flaky(group, body):                                # the server deletes, then the add fails once
        calls.append(group)
        if len(calls) == 1:
            fake.items = [i for i in fake.items if i["name"] != group]
            return __import__("httpx").Response(500, json={"ErrorCode": 1500, "Description": "duplicate key"})
        return real(group, body)
    fake._replace_group = flaky
    with pytest.raises(ToolError, match="previous 3 item\\(s\\) of 'Demo' were restored"):
        await confirm(app, req["confirm_token"])
    assert sorted(i["code"] for i in group_items(fake, "Demo")) == sorted(before)


@pytest.mark.parametrize("write_mode", ["update"])
async def test_replace_refused_when_group_changed(app, fake, write_mode):
    req = await request(app, "Demo", rows(), replace=True)
    fake.items[-1]["content"] = json.dumps({"Name": "edited"})
    with pytest.raises(ToolError, match="changed after the request"):
        await confirm(app, req["confirm_token"])
