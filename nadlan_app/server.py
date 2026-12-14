"""Nadlan IL — MCP app for Israeli home buyers, built only on official open government data.

Run locally:   python -m nadlan_app.server            (HTTP on :8000/mcp)
Health check:  GET /health      Live data check: GET /selftest
"""
from __future__ import annotations

import hmac
import html
import logging
import re
import os
import time
from collections import Counter, deque
from pathlib import Path
from typing import Annotated

from pydantic import Field
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse

from mcp.server.mcpserver import MCPServer
from mcp.types import Icon, ToolAnnotations

from . import datagov
from .datagov import DataGovClient, DataGovError

APP_NAME = "Nadlan IL"
SOURCE_NOTE = ("Source: data.gov.il — Israel's official open government data portal. "
               "General information only, not legal/planning/financial advice; data may be outdated. "
               "Verify with the relevant authority (e.g. the municipality) before any decision.")
DEALS_NOTE = ("Recorded sale prices for specific apartments are not available through this app. "
              "Users can look them up for free on the official site https://www.nadlan.gov.il")

INSTRUCTIONS = f"""Nadlan IL helps people buying or renting a home in Israel check an area using official open data:
urban renewal / פינוי-בינוי complexes, active construction sites (noise, future supply),
Mechir LaMishtaken / דירה בהנחה lotteries, and the housing development pipeline.
Pass the city in Hebrew when possible (e.g. 'תל אביב יפו', 'חולון') and optionally a street name.
Records come from different ministries, so field names vary: summarise them in plain language.
Always remind the user briefly that this is general information that may be outdated, and that they should
verify with the relevant authority (municipality, urban-renewal administration) before deciding.
{DEALS_NOTE}
Answer in the user's language."""

PUBLIC_URL = os.environ.get("PUBLIC_URL", "https://nadlan-il.onrender.com").rstrip("/")
STATIC = Path(__file__).parent / "static"

mcp = MCPServer(name=APP_NAME, title="Nadlan IL — מידע לקוני דירות", instructions=INSTRUCTIONS,
                version="0.3.0", website_url="https://github.com/ofekpeso-spec/nadlan-app",
                icons=[Icon(src=f"{PUBLIC_URL}/icon.png", mime_type="image/png", sizes=["1024x1024"])])

# ---- anonymous usage stats (in memory; reset when the server restarts) ------
log = logging.getLogger("nadlan.usage")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
from datetime import datetime
from zoneinfo import ZoneInfo

_IL = ZoneInfo("Asia/Jerusalem")


def _now_il() -> str:
    return datetime.now(_IL).strftime("%d/%m/%Y %H:%M")


STATS = {"since": _now_il(), "calls": 0, "filtered": 0,
         "by_tool": Counter(), "by_city": Counter(), "recent": deque(maxlen=30)}

_W = r"[A-Za-z][a-z]+(?:[A-Z][a-z]+)*"  # Holon, LeZion, McDonald – not chOdFZ
_LATIN_WORD = re.compile(rf"^{_W}(?:[ '\-]{_W}|[ '\-][a-z]+)*$")


def looks_real(query: str | None) -> bool:
    """Heuristic: a real user asks about a real place name; automated scanners send random strings.

    Hebrew text counts as real. Latin text must look like normal words (no digits, no
    random mixed case like 'chOdFZ', at least 4 letters, contains a vowel), e.g. 'Holon', 'Ramat Gan'.
    """
    q = (query or "").strip()
    if not q:
        return False
    if re.search(r"[\u0590-\u05FF]", q):
        return True
    letters = re.sub(r"[^A-Za-z]", "", q)
    return bool(_LATIN_WORD.match(q)) and len(letters) >= 4 and bool(re.search(r"[aeiouyAEIOUY]", q))


def track(tool: str, city: str | None = None, street: str | None = None) -> None:
    """Record which tool was used and for which city/street. No user identity is available or stored.

    Calls whose place name looks machine-generated (e.g. directory health scans) are counted
    separately in STATS["filtered"] so the page shows real usage.
    """
    real = looks_real(city)
    log.info("USAGE tool=%s city=%s street=%s real=%s", tool, city or "-", street or "-", real)
    if not real:
        STATS["filtered"] += 1
        return
    STATS["calls"] += 1
    STATS["by_tool"][tool] += 1
    STATS["by_city"][city.strip()] += 1
    STATS["recent"].appendleft({"time": _now_il(), "tool": tool,
                                "city": city, "street": street})
_client: DataGovClient | None = None
READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True)

City = Annotated[str, Field(description="City / town in Israel, preferably in Hebrew, e.g. 'חולון'")]
Street = Annotated[str | None, Field(description="Optional street name, e.g. 'סוקולוב'")]
Limit = Annotated[int, Field(ge=1, le=50, description="Max records to return")]


def client() -> DataGovClient:
    global _client
    if _client is None:
        _client = DataGovClient()
    return _client


def set_client(c: DataGovClient | None) -> None:  # used by tests
    global _client
    _client = c


def _run(dataset: str, city: str, street: str | None, limit: int) -> dict:
    try:
        res = datagov.lookup(client(), dataset, city.strip(), (street or "").strip() or None, limit)
        return {"ok": True, **res, "source": SOURCE_NOTE}
    except DataGovError as e:
        return {"ok": False, "error": "The government open-data service is not responding right now. "
                                      "Please try again in a minute.", "detail": str(e)}


@mcp.tool(title="Urban renewal (פינוי-בינוי) near a street", annotations=READ_ONLY)
def urban_renewal_projects(city: City, street: Street = None, limit: Limit = 20) -> dict:
    """Officially declared urban-renewal (פינוי-בינוי) complexes in a city or on a street.
    Useful to know if a building may be demolished and rebuilt, or if the area will change a lot."""
    track("urban_renewal_projects", city, street)
    return _run("urban_renewal", city, street, limit)


@mcp.tool(title="Active construction sites nearby", annotations=READ_ONLY)
def construction_sites(city: City, street: Street = None, limit: Limit = 20) -> dict:
    """Active construction sites in a city or on a street: signals noise/dust now and new supply later."""
    track("construction_sites", city, street)
    return _run("construction_sites", city, street, limit)


@mcp.tool(title="Mechir LaMishtaken / Dira BeHanacha lotteries", annotations=READ_ONLY)
def subsidized_housing_lotteries(city: City, limit: Limit = 20) -> dict:
    """Government subsidized-housing lotteries (מחיר למשתכן / דירה בהנחה) in a city,
    including prices per sqm where published. Good benchmark for eligible buyers."""
    track("subsidized_housing_lotteries", city)
    return _run("mechir_lamishtaken", city, None, limit)


@mcp.tool(title="Housing development pipeline", annotations=READ_ONLY)
def housing_pipeline(city: City, limit: Limit = 20) -> dict:
    """Planned / in-progress housing supply in a city (how many new units are coming)."""
    track("housing_pipeline", city)
    return _run("housing_pipeline", city, None, limit)


@mcp.tool(title="Area check for home buyers", annotations=READ_ONLY)
def area_report(city: City, street: Street = None) -> dict:
    """One-call overview of a city/street: urban renewal, construction sites, subsidized lotteries
    and housing pipeline counts with a few example records each. Start here for general questions."""
    track("area_report", city, street)
    sections = {}
    for key, ds, use_street in [("urban_renewal", "urban_renewal", True),
                                ("construction_sites", "construction_sites", True),
                                ("subsidized_lotteries", "mechir_lamishtaken", False),
                                ("housing_pipeline", "housing_pipeline", False)]:
        r = _run(ds, city, street if use_street else None, 5)
        sections[key] = r if not r.get("ok") else {
            "matches": r["matches"], "scope": r.get("scope"), "examples": r["records"], **(
                {"note": r["note"]} if r.get("note") else {})}
    return {"ok": True, "city": city, "street": street, "sections": sections,
            "deal_prices": DEALS_NOTE, "source": SOURCE_NOTE}


@mcp.tool(title="Search Israeli open datasets", annotations=READ_ONLY)
def find_open_datasets(query: Annotated[str, Field(description="Topic in Hebrew or English, e.g. 'גני ילדים חולון'")]) -> dict:
    """Search the data.gov.il catalogue for other official datasets (schools, transport, environment...).
    Returns resource IDs that can be queried with query_open_dataset."""
    track("find_open_datasets", query)
    try:
        return {"ok": True, "datasets": client().find_datasets(query), "source": SOURCE_NOTE}
    except DataGovError as e:
        return {"ok": False, "error": str(e)}


@mcp.tool(title="Query an open dataset", annotations=READ_ONLY)
def query_open_dataset(
    resource_id: Annotated[str, Field(description="resource_id from find_open_datasets")],
    text: Annotated[str | None, Field(description="Free-text filter, e.g. a city or street")] = None,
    limit: Limit = 20,
) -> dict:
    """Read records from any queryable data.gov.il resource, optionally filtered by free text."""
    track("query_open_dataset", text)
    try:
        res = client().search(resource_id, q=text, limit=limit)
        return {"ok": True, **res, "source": SOURCE_NOTE}
    except DataGovError as e:
        return {"ok": False, "error": str(e)}


@mcp.custom_route("/", methods=["GET"])
async def home(_: Request) -> FileResponse:
    return FileResponse(STATIC / "index.html", media_type="text/html; charset=utf-8")


@mcp.custom_route("/icon.png", methods=["GET"])
async def icon(_: Request) -> FileResponse:
    return FileResponse(STATIC / "icon.png", media_type="image/png")


@mcp.custom_route("/favicon.ico", methods=["GET"])
async def favicon(_: Request) -> FileResponse:
    return FileResponse(STATIC / "favicon.ico", media_type="image/x-icon")


TOOL_NAMES_HE = {"area_report": "סקירת אזור", "urban_renewal_projects": "פינוי־בינוי",
                 "construction_sites": "אתרי בנייה", "subsidized_housing_lotteries": "מחיר למשתכן",
                 "housing_pipeline": "דירות בדרך", "find_open_datasets": "חיפוש מאגרים",
                 "query_open_dataset": "שאילתת מאגר"}


def _stats_allowed(request: Request) -> bool:
    key = os.environ.get("STATS_KEY")
    if not key:
        return True
    given = request.query_params.get("key", "")
    return hmac.compare_digest(given.encode(), key.encode())


def _stats_payload() -> dict:
    return {
        "since": STATS["since"], "note": "Counts reset when the server restarts.",
        "real_calls": STATS["calls"], "filtered_automated_calls": STATS["filtered"],
        "by_tool": dict(STATS["by_tool"].most_common()),
        "top_cities": dict(STATS["by_city"].most_common(15)),
        "recent": list(STATS["recent"]),
    }


@mcp.custom_route("/stats.json", methods=["GET"])
async def stats_json(request: Request) -> JSONResponse:
    if not _stats_allowed(request):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    return JSONResponse(_stats_payload())


@mcp.custom_route("/stats", methods=["GET"])
async def stats(request: Request) -> HTMLResponse:
    """Readable Hebrew usage page. Set STATS_KEY on the server and open /stats?key=... to keep it private."""
    if not _stats_allowed(request):
        return HTMLResponse("<h1 dir=rtl>אין גישה</h1>", status_code=403)
    d = _stats_payload()
    e = html.escape

    def rows(items, cols):
        if not items:
            return f'<tr><td colspan="{cols}" class="empty">עדיין אין</td></tr>'
        return "".join(items)

    tools = rows([f"<tr><td>{e(TOOL_NAMES_HE.get(k, k))}</td><td>{v}</td></tr>" for k, v in d["by_tool"].items()], 2)
    cities = rows([f"<tr><td>{e(k)}</td><td>{v}</td></tr>" for k, v in d["top_cities"].items()], 2)
    recent = rows([f"<tr><td>{e(r['time'])}</td><td>{e(TOOL_NAMES_HE.get(r['tool'], r['tool']))}</td>"
                   f"<td>{e(r['city'] or '')}</td><td>{e(r['street'] or '')}</td></tr>" for r in d["recent"]], 4)
    page = f"""<!DOCTYPE html><html lang="he" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="robots" content="noindex">
<title>Nadlan IL · סטטיסטיקות</title><link rel="icon" href="/favicon.ico">
<style>body{{font-family:system-ui,Arial,sans-serif;background:#f7f8fb;color:#14213d;margin:0;padding:20px;line-height:1.5}}
.w{{max-width:760px;margin:0 auto}}h1{{font-size:24px;margin:0 0 4px}}.sub{{color:#5b6478;font-size:14px;margin:0 0 18px}}
.cards{{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-bottom:18px}}
.card{{background:#fff;border:1px solid #e4e8f0;border-radius:12px;padding:14px}}.n{{font-size:32px;font-weight:700;color:#1852a8}}
.n.muted{{color:#8a93a6}}.l{{color:#5b6478;font-size:14px}}h2{{font-size:17px;margin:20px 0 8px}}
table{{width:100%;border-collapse:collapse;background:#fff;border:1px solid #e4e8f0;border-radius:12px;overflow:hidden;font-size:14px}}
td,th{{padding:8px 10px;border-bottom:1px solid #eef1f6;text-align:right}}th{{background:#f1f4f9;font-weight:600}}
.empty{{color:#8a93a6;text-align:center}}.note{{color:#8a93a6;font-size:13px;margin-top:18px}}</style></head>
<body><div class="w"><h1>📊 Nadlan IL · שימוש</h1><p class="sub">מאז {e(d["since"])} · שעון ישראל · מתאפס כשהשרת מופעל מחדש</p>
<div class="cards"><div class="card"><div class="n">{d["real_calls"]}</div><div class="l">חיפושים אמיתיים</div></div>
<div class="card"><div class="n muted">{d["filtered_automated_calls"]}</div><div class="l">בדיקות אוטומטיות (סוננו)</div></div></div>
<h2>לפי כלי</h2><table><tr><th>כלי</th><th>פעמים</th></tr>{tools}</table>
<h2>ערים מובילות</h2><table><tr><th>עיר</th><th>פעמים</th></tr>{cities}</table>
<h2>חיפושים אחרונים</h2><table><tr><th>מתי</th><th>כלי</th><th>עיר</th><th>רחוב</th></tr>{recent}</table>
<p class="note">אין כאן שום פרט מזהה על המשתמשים, רק מה שחיפשו. נתונים רשמיים לאורך זמן: לוח הבקרה של Claude Directory.</p>
</div></body></html>"""
    return HTMLResponse(page)


@mcp.custom_route("/health", methods=["GET"])
async def health(_: Request) -> JSONResponse:
    return JSONResponse({"status": "ok", "app": APP_NAME, "version": "0.3.0"})


@mcp.custom_route("/selftest", methods=["GET"])
async def selftest(request: Request) -> JSONResponse:
    """Live check of every dataset, viewable from any browser."""
    import anyio

    city = request.query_params.get("city", "תל אביב")

    def run() -> dict:
        c = client()
        c.diagnostics.clear()
        report: dict = {"city": city, "datasets": {}}
        ok_all = True
        for name, meta in datagov.DATASETS.items():
            try:
                res = c.search(meta["resource_id"], q=city, limit=3)
                report["datasets"][name] = {"ok": True, "total_for_city": res["total"],
                                            "fields": res["fields"], "sample": res["records"][:1]}
            except Exception as e:  # noqa: BLE001
                ok_all = False
                report["datasets"][name] = {"ok": False, "error": str(e)}
        report["result"] = "OK" if ok_all else "FAIL"
        report["attempts"] = list(c.diagnostics)
        return report

    data = await anyio.to_thread.run_sync(run)
    data = {"result": data.pop("result"), **data}
    return JSONResponse(data, status_code=200 if data["result"] == "OK" else 500)


def main() -> None:
    import uvicorn
    host = os.environ.get("HOST", "0.0.0.0")
    app = mcp.streamable_http_app(stateless_http=True, json_response=True, host=host)
    uvicorn.run(app, host=host, port=int(os.environ.get("PORT", "8000")))


if __name__ == "__main__":
    main()
