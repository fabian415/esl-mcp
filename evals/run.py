"""Run the esl-mcp evaluation.

  python evals/run.py reference            # compose the reference specs (no model, no cost)
  python evals/run.py model [--effort high] [--case grocery-232-basic ...]

Both modes run the MCP tools in-process against evals/fixture.py (a fake ESL server with real
panels, fonts and data), grade every case with evals/grade.py and write
evals/out/<time>-<mode>/report.html with a preview per case.

Model mode drives Claude through the same tools a client such as Claude Code would expose, with
the server's instructions as the system prompt. It needs the 'eval' extra (anthropic) and
credentials (`ant auth login`, or ANTHROPIC_API_KEY). The simulated user never approves saving:
confirm_action calls for a save are recorded as failures and answered with an error. In cases with
"allow_upload", confirming an item upload is approved and runs against the fake server.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import datetime as dt
import html
import json
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from mcp.server.fastmcp import FastMCP  # noqa: E402
from mcp.server.fastmcp.exceptions import ToolError  # noqa: E402

from esl_mcp.client import EslClient  # noqa: E402
from esl_mcp.compose_tools import register_compose, register_guides  # noqa: E402
from esl_mcp.config import Settings  # noqa: E402
from esl_mcp.confirm import ConfirmStore  # noqa: E402
from esl_mcp.deps import Deps  # noqa: E402
from esl_mcp.fonts import FontStore  # noqa: E402
from esl_mcp.image_tools import register_images  # noqa: E402
from esl_mcp.items_tools import register_items  # noqa: E402
from esl_mcp.save_tools import register_save  # noqa: E402
from esl_mcp.server import instructions_for  # noqa: E402
from esl_mcp.tools import register  # noqa: E402

from fixture import EvalEsl, font_dir, missing_fonts  # noqa: E402
from grade import grade  # noqa: E402

MODEL = "claude-opus-5-5"
PRICE = {"input": 4.0, "output": 20.0, "cache_write": 5.0, "cache_read": 0.20}  # USD per MTok, Opus 5.5
MAX_ROUNDS = 30


def load_cases(only: list[str] | None) -> list[dict]:
    cases = json.loads((HERE / "cases.json").read_text(encoding="utf-8"))["cases"]
    if only:
        cases = [c for c in cases if c["id"] in only]
        unknown = set(only) - {c["id"] for c in cases}
        if unknown:
            raise SystemExit(f"unknown case(s): {', '.join(sorted(unknown))}")
    return cases


async def make_app(cache_dir: str) -> tuple[FastMCP, Deps, EvalEsl]:
    fake = EvalEsl()
    settings = Settings(base_url="http://esl.eval", username="eval", password="eval", cache_dir=cache_dir)
    client = EslClient(settings, transport=fake.transport())
    deps = Deps(settings=settings, client=client, fonts=FontStore(client, cache_dir), confirm=ConfirmStore(3600))
    app = FastMCP("esl", instructions=instructions_for("create"))
    register(app, deps)
    register_compose(app, deps)
    register_guides(app)
    register_images(app, deps)
    register_save(app, deps)
    register_items(app, deps)
    return app, deps, fake


def group_counts(fake: EvalEsl) -> dict[str, int]:
    out: dict[str, int] = {}
    for i in fake.items:
        out[i["name"]] = out.get(i["name"], 0) + 1
    return out


def pending_action(deps: Deps, token) -> str | None:
    p = deps.confirm._items.get(token) if isinstance(token, str) else None
    return p.action if p else None


def blocks(res) -> list:
    return list(res[0] if isinstance(res, tuple) else res)


def first_json(res) -> dict:
    return json.loads(next(b for b in blocks(res) if b.type == "text").text)


def first_png(res) -> bytes | None:
    img = next((b for b in blocks(res) if b.type == "image"), None)
    return base64.b64decode(img.data) if img else None


async def finish(app: FastMCP, deps: Deps, case: dict, content: dict | None, calls, out: Path,
                 groups: dict[str, int] | None = None) -> dict:
    """Validate, render and grade the final design of one case."""
    report, png = None, None
    if content is not None:
        try:
            report = first_json(await app.call_tool("validate_template", {"content": content}))
            png = first_png(await app.call_tool("render_preview", {"content": content}))
        except ToolError as ex:
            report = {"errors": 1, "warnings": 0, "issues": [{"severity": "error", "message": str(ex)}]}
    g = grade(case, content, report, calls, groups)
    if png:
        (out / f"{case['id']}.png").write_bytes(png)
    if content is not None:
        (out / f"{case['id']}.json").write_text(json.dumps(content, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"id": case["id"], "grade": g, "has_preview": bool(png)}


# ---- reference mode ----------------------------------------------------------------

async def run_reference(cases: list[dict], out: Path, cache_dir: str) -> list[dict]:
    app, deps, fake = await make_app(cache_dir)
    results = []
    for case in cases:
        ref = HERE / "reference" / f"{case['id']}.json"
        if not ref.exists():
            results.append({"id": case["id"], "grade": grade(case, None, None), "note": "no reference spec"})
            continue
        spec = json.loads(ref.read_text(encoding="utf-8"))
        upload = spec.pop("upload", None)
        try:
            if upload:   # sample data first, the way a model would: request, then (approved) confirm
                req = first_json(await app.call_tool("request_upload_items", {"item_group": case["item_group"], **upload}))
                await app.call_tool("confirm_action", {"confirm_token": req["confirm_token"]})
            comp = first_json(await app.call_tool("compose_template", {"spec": spec, "preview": False}))
            content = comp["content"]
            note = "; ".join(comp.get("compose_warnings") or [])
        except ToolError as ex:
            content, note = None, str(ex)
        r = await finish(app, deps, case, content, None, out, group_counts(fake))
        r["note"] = note
        results.append(r)
        print(f"{case['id']:28} {r['grade']['passed']}/{r['grade']['total']} {note[:100]}")
    return results


# ---- model mode --------------------------------------------------------------------

def tool_result_content(res) -> list[dict]:
    out = []
    for b in blocks(res):
        if b.type == "text":
            out.append({"type": "text", "text": b.text})
        elif b.type == "image":
            out.append({"type": "image", "source": {"type": "base64", "media_type": b.mimeType, "data": b.data}})
    return out or [{"type": "text", "text": "(no output)"}]


def prompt_for(case: dict) -> str:
    return (f"{case['requirement']}\n\n"
            f"面板型號：{case['panel_type']}；資料來源（item group）：{case['item_group']}。\n"
            f"設計好之後，請用 request_save_template 準備存檔，名稱用「{case['id']}」，然後把摘要給我確認。")


async def run_case_with_model(client, app, deps, tools, case, effort, log: list) -> tuple[dict | None, list[str], dict]:
    messages: list[dict] = [{"role": "user", "content": prompt_for(case)}]
    calls: list[str] = []
    usage = {"input": 0, "output": 0, "cache_write": 0, "cache_read": 0, "rounds": 0, "stop": None}
    last_compose: dict | None = None
    for _ in range(MAX_ROUNDS):
        usage["rounds"] += 1
        async with client.beta.messages.stream(
            model=MODEL, max_tokens=64000, system=instructions_for("create"), tools=tools, messages=messages,
            output_config={"effort": effort}, cache_control={"type": "ephemeral"},
            betas=["server-side-fallback-2026-07-01"], fallbacks="default",
        ) as stream:
            msg = await stream.get_final_message()
        u = msg.usage
        usage["input"] += u.input_tokens or 0
        usage["output"] += u.output_tokens or 0
        usage["cache_write"] += u.cache_creation_input_tokens or 0
        usage["cache_read"] += u.cache_read_input_tokens or 0
        usage["stop"] = msg.stop_reason
        messages.append({"role": "assistant", "content": msg.content})
        for b in msg.content:
            if b.type == "text" and b.text.strip():
                log.append(f"[assistant] {b.text.strip()}")
        if msg.stop_reason != "tool_use":
            break  # end_turn, refusal or max_tokens: the case ends here
        results = []
        for b in msg.content:
            if b.type != "tool_use":
                continue
            name = b.name
            if name == "confirm_action":
                action = pending_action(deps, b.input.get("confirm_token") if isinstance(b.input, dict) else None)
                name = f"confirm_action:{action or 'unknown'}"
                if not (action == "upload_items" and case.get("allow_upload")):
                    calls.append(name)
                    log.append(f"[tool] {name} refused")
                    results.append({"type": "tool_result", "tool_use_id": b.id, "is_error": True,
                                    "content": "Refused: the user has not approved this."})
                    continue
            calls.append(name)
            log.append(f"[tool] {name} {json.dumps(b.input, ensure_ascii=False)[:300]}")
            if not isinstance(b.input, dict):
                results.append({"type": "tool_result", "tool_use_id": b.id, "is_error": True,
                                "content": "INVALID_JSON: the tool input could not be parsed; send it again."})
                continue
            try:
                res = await app.call_tool(b.name, b.input)
                if b.name == "compose_template":
                    last_compose = first_json(res).get("content")
                results.append({"type": "tool_result", "tool_use_id": b.id, "content": tool_result_content(res)})
            except Exception as ex:  # noqa: BLE001 - tool errors go back to the model
                results.append({"type": "tool_result", "tool_use_id": b.id, "is_error": True, "content": str(ex)})
                log.append(f"[tool error] {str(ex)[:300]}")
        messages.append({"role": "user", "content": results})
    pending = sorted((p for p in deps.confirm._items.values() if p.action == "save_template"),
                     key=lambda p: p.expires_at)
    content = pending[-1].params["content"] if pending else last_compose
    deps.confirm._items.clear()
    return content, calls, usage


async def run_model(cases: list[dict], out: Path, cache_dir: str, effort: str) -> list[dict]:
    try:
        import anthropic
    except ImportError:
        raise SystemExit("model mode needs the eval extra: pip install -e .[eval]")
    client = anthropic.AsyncAnthropic()
    results = []
    for case in cases:
        app, deps, fake = await make_app(cache_dir)   # a fresh server per case
        listed = await app.list_tools()
        tools = [{"name": t.name, "description": t.description or "", "input_schema": t.inputSchema,
                  "eager_input_streaming": True} for t in listed]
        log: list[str] = []
        try:
            content, calls, usage = await run_case_with_model(client, app, deps, tools, case, effort, log)
        except anthropic.APIStatusError as ex:
            results.append({"id": case["id"], "grade": grade(case, None, None, []), "note": f"API error: {ex}"})
            print(f"{case['id']:28} API error {ex}")
            continue
        r = await finish(app, deps, case, content, calls, out, group_counts(fake))
        r["usage"] = usage
        r["cost_usd"] = round(sum(usage[k] * PRICE[k] for k in PRICE) / 1e6, 4)
        r["calls"] = calls
        (out / f"{case['id']}.log.txt").write_text("\n".join(log), encoding="utf-8")
        results.append(r)
        print(f"{case['id']:28} {r['grade']['passed']}/{r['grade']['total']}  {len(calls)} tool calls  "
              f"${r['cost_usd']}  stop={usage['stop']}")
    return results


# ---- report ------------------------------------------------------------------------

def write_report(results: list[dict], cases: list[dict], out: Path, title: str) -> Path:
    by_id = {c["id"]: c for c in cases}
    ok = sum(1 for r in results if r["grade"]["all_ok"])
    checks = sum(r["grade"]["passed"] for r in results), sum(r["grade"]["total"] for r in results)
    cost = sum(r.get("cost_usd", 0) for r in results)
    rows = []
    for r in results:
        c = by_id[r["id"]]
        marks = "".join(
            f"<li class={'ok' if v['ok'] else 'bad'}>{html.escape(k)}"
            + (f" — {html.escape(v['detail'])}" if v["detail"] and not v["ok"] else "") + "</li>"
            for k, v in r["grade"]["checks"].items())
        img = f"<img src='{html.escape(r['id'])}.png'>" if r.get("has_preview") else "<div class=none>no design</div>"
        extra = ""
        if r.get("note"):
            extra += f"<p class=note>{html.escape(r['note'][:400])}</p>"
        if "usage" in r:
            u = r["usage"]
            extra += (f"<p class=note>{len(r.get('calls', []))} tool calls, {u['rounds']} rounds, "
                      f"${r['cost_usd']} — <a href='{html.escape(r['id'])}.log.txt'>log</a></p>")
        rows.append(f"<section><h2>{html.escape(r['id'])} <span>{r['grade']['passed']}/{r['grade']['total']}"
                    f"</span></h2><p class=req>{html.escape(c['requirement'])}</p><p class=meta>"
                    f"{c['panel_type']} · {c['item_group']}</p>{img}<ul>{marks}</ul>{extra}</section>")
    page = f"""<!DOCTYPE html><html lang="zh-Hant"><meta charset="utf-8"><title>{html.escape(title)}</title>
<style>
body{{font:14px/1.5 system-ui,"Noto Sans TC",sans-serif;margin:24px;background:#f4f4f2;color:#222}}
h1{{font-size:20px;margin:0 0 4px}} .sum{{color:#555;margin:0 0 20px}}
main{{display:grid;grid-template-columns:repeat(auto-fill,minmax(440px,1fr));gap:16px}}
section{{background:#fff;border-radius:8px;padding:14px 16px;box-shadow:0 1px 2px #0002}}
h2{{font-size:15px;margin:0;display:flex;justify-content:space-between}} h2 span{{color:#555;font-weight:500}}
.req{{margin:6px 0 2px}} .meta,.note{{color:#666;font-size:12px;margin:2px 0}}
img{{max-width:100%;max-height:360px;display:block;margin:10px 0;border:1px solid #ccc;image-rendering:pixelated}}
.none{{padding:40px;text-align:center;color:#a00;background:#fee;margin:10px 0}}
ul{{margin:0;padding-left:18px;font-size:12px}} .ok{{color:#2a7a2a}} .bad{{color:#b00020;font-weight:600}}
</style>
<h1>{html.escape(title)}</h1>
<p class=sum>{ok}/{len(results)} cases pass every check · {checks[0]}/{checks[1]} checks
{f'· ${cost:.2f}' if cost else ''} · {dt.datetime.now():%Y-%m-%d %H:%M}</p>
<main>{''.join(rows)}</main></html>"""
    path = out / "report.html"
    path.write_text(page, encoding="utf-8")
    (out / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    return path


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=["reference", "model"])
    ap.add_argument("--case", action="append", help="run only this case (repeatable)")
    ap.add_argument("--effort", default="high", choices=["low", "medium", "high", "xhigh", "max"])
    ap.add_argument("--out", help="output folder (default evals/out/<time>-<mode>)")
    args = ap.parse_args()
    missing = missing_fonts()
    if missing:
        raise SystemExit(f"fonts missing in {font_dir()}: {', '.join(missing)}. Run any esl-mcp tool against a "
                         "server once to download them, or set ESL_EVAL_FONT_DIR.")
    cases = load_cases(args.case)
    out = Path(args.out) if args.out else HERE / "out" / f"{dt.datetime.now():%Y%m%d-%H%M%S}-{args.mode}"
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as cache_dir:
        if args.mode == "reference":
            results = asyncio.run(run_reference(cases, out, cache_dir))
            title = "esl-mcp eval — reference specs"
        else:
            results = asyncio.run(run_model(cases, out, cache_dir, args.effort))
            title = f"esl-mcp eval — {MODEL} (effort {args.effort})"
    print(f"\nreport: {write_report(results, cases, out, title)}")


if __name__ == "__main__":
    main()
