"""
server.py — Web frontend backend for the job-search pipeline.

Run from the project folder (next to auto_crawler.py):
    pip install fastapi uvicorn
    uvicorn server:app --port 8000
then open http://localhost:8000

What it does:
  - Reads every .txt in reports/{strong_match,possible,no_match,failed}
  - Serves each report as a table row (JSON record on the last line of the file;
    older reports with the pipe-delimited last line are parsed too)
  - Stores application status in reports/status.json (reports are never rewritten)
  - Starts / stops auto_crawler.py and streams its output to the browser
"""

import asyncio
import json
import os
import re
import sys
import subprocess
from collections import deque
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel

BASE_DIR    = Path(__file__).parent
REPORTS_DIR = BASE_DIR / "reports"
WEB_DIR     = BASE_DIR / "web"
STATUS_FILE = REPORTS_DIR / "status.json"
FOLDERS     = ["strong_match", "possible", "no_match", "failed"]

STATUSES = {
    "not_applied", "applied", "ghosted",
    "rejected", "interview", "rejected_interview",
}
GHOST_AFTER_DAYS = 14

@asynccontextmanager
async def lifespan(_app: FastAPI):
    yield
    await crawler.stop()


app = FastAPI(lifespan=lifespan)


# ── Report parsing ────────────────────────────────────────────────────────────

_PIPE_KEYS = ["visited", "region", "work_type", "location", "company", "pay_rate"]
_PCT_RE    = re.compile(r"Skill match:.*?(\d+)%")


def _parse_last_line(text: str) -> dict:
    last = next((l.strip() for l in reversed(text.splitlines()) if l.strip()), "")

    # New format: JSON object
    if last.startswith("{"):
        try:
            rec = json.loads(last)
            if isinstance(rec, dict):
                return rec
        except json.JSONDecodeError:
            pass

    # Legacy format: date|region|type|location|company|pay|title|url
    parts = last.split("|")
    if len(parts) >= 8:
        rec = dict(zip(_PIPE_KEYS, parts[:6]))
        rec["title"] = "|".join(parts[6:-1])
        rec["url"]   = parts[-1]
        return rec

    first = text.splitlines()[0].strip() if text else ""
    return {"url": first if first.startswith("http") else ""}


def parse_report(path: Path, folder: str) -> dict:
    text = path.read_text(encoding="utf-8", errors="replace")
    rec  = _parse_last_line(text)

    match = rec.get("match")
    if match is None and folder != "failed":
        m = _PCT_RE.search(text)
        match = int(m.group(1)) if m else None

    return {
        "id":        path.stem,
        "folder":    folder,
        "file":      path.name,
        "url":       rec.get("url") or "",
        "visited":   rec.get("visited") or "-",
        "region":    rec.get("region") or "-",
        "work_type": rec.get("work_type") or "-",
        "location":  rec.get("location") or "-",
        "company":   rec.get("company") or "-",
        "pay_rate":  rec.get("pay_rate") or "-",
        "title":     rec.get("title") or "-",
        "match":     match,
        "mtime":     path.stat().st_mtime,
    }


def save_statuses(statuses: dict[str, dict[str, str]]) -> None:
    REPORTS_DIR.mkdir(exist_ok=True)
    tmp = STATUS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(statuses, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(STATUS_FILE)


def load_statuses() -> dict[str, dict[str, str]]:
    if not STATUS_FILE.exists():
        return {}
    try:
        raw = json.loads(STATUS_FILE.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("reports/status.json must contain an object")

    statuses = {}
    migrated = False
    for job_id, value in raw.items():
        if isinstance(value, str):
            record = {"status": value}
            if value == "applied":
                record["applied_on"] = date.today().strftime("%d/%m/%Y")
            migrated = True
        elif isinstance(value, dict) and isinstance(value.get("status"), str):
            record = {"status": value["status"]}
            applied_on = value.get("applied_on")
            if isinstance(applied_on, str):
                record["applied_on"] = applied_on
        else:
            raise ValueError(f"Invalid status record for report {job_id}")
        if record["status"] not in STATUSES:
            raise ValueError(f"Invalid status for report {job_id}: {record['status']}")
        statuses[job_id] = record

    if migrated:
        save_statuses(statuses)
    return statuses


def expire_applied_statuses(
    statuses: dict[str, dict[str, str]],
    today: date | None = None,
) -> bool:
    today = today or date.today()
    changed = False
    for record in statuses.values():
        if record["status"] != "applied" or not record.get("applied_on"):
            continue
        try:
            applied_on = datetime.strptime(record["applied_on"], "%d/%m/%Y").date()
        except ValueError:
            continue
        if (today - applied_on).days >= GHOST_AFTER_DAYS:
            record["status"] = "ghosted"
            changed = True
    return changed


# ── Report endpoints ──────────────────────────────────────────────────────────

@app.get("/api/reports")
def list_reports():
    statuses = load_statuses()
    if expire_applied_statuses(statuses):
        save_statuses(statuses)
    rows = []
    for folder in FOLDERS:
        d = REPORTS_DIR / folder
        if not d.is_dir():
            continue
        for path in d.glob("*.txt"):
            row = parse_report(path, folder)
            status_record = statuses.get(row["id"], {"status": "not_applied"})
            row["status"] = status_record["status"]
            row["applied_on"] = status_record.get("applied_on")
            rows.append(row)
    rows.sort(key=lambda r: r["mtime"], reverse=True)
    return rows


@app.get("/api/reports/{folder}/{name}", response_class=PlainTextResponse)
def read_report(folder: str, name: str):
    if folder not in FOLDERS or "/" in name or "\\" in name or not name.endswith(".txt"):
        raise HTTPException(404)
    path = REPORTS_DIR / folder / name
    if not path.is_file():
        raise HTTPException(404)
    return path.read_text(encoding="utf-8", errors="replace")


class StatusBody(BaseModel):
    id: str
    status: str


@app.put("/api/status")
def set_status(body: StatusBody):
    if body.status not in STATUSES:
        raise HTTPException(400, "Unknown status")
    if not re.fullmatch(r"[\w\-]+", body.id):
        raise HTTPException(400, "Bad id")
    statuses = load_statuses()
    previous = statuses.get(body.id, {"status": "not_applied"})
    record = {"status": body.status}
    if body.status == "applied":
        applied_on = previous.get("applied_on")
        if previous["status"] != "applied" or not applied_on:
            applied_on = date.today().strftime("%d/%m/%Y")
        record["applied_on"] = applied_on
    elif body.status == "ghosted" and previous["status"] == "applied":
        record["applied_on"] = previous.get("applied_on", "")
    statuses[body.id] = record
    save_statuses(statuses)
    return {"ok": True, **record}


# ── Crawler process control ───────────────────────────────────────────────────

class Crawler:
    def __init__(self) -> None:
        self.proc: asyncio.subprocess.Process | None = None
        self.log: deque[str] = deque(maxlen=3000)
        self.subs: set[asyncio.Queue] = set()

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    def broadcast(self, event: dict) -> None:
        for q in list(self.subs):
            q.put_nowait(event)

    def emit_line(self, text: str) -> None:
        self.log.append(text)
        self.broadcast({"type": "line", "text": text})

    async def _pump(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout is not None
        async for raw in proc.stdout:
            self.emit_line(raw.decode("utf-8", errors="replace").rstrip("\r\n"))
        code = await proc.wait()
        self.emit_line(f"[server] Crawler exited (code {code}).")
        self.broadcast({"type": "state", "running": False})

    async def start(self, args: list[str]) -> None:
        if self.running:
            raise HTTPException(409, "Crawler is already running")
        self.log.clear()
        env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
        self.proc = await asyncio.create_subprocess_exec(
            sys.executable, "-u", "auto_crawler.py", *args,
            cwd=str(BASE_DIR), env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            creationflags=(
                subprocess.CREATE_NEW_CONSOLE if os.name == "nt" else 0
            ),
        )
        self.emit_line(f"[server] $ python auto_crawler.py {' '.join(args)}")
        self.broadcast({"type": "state", "running": True})
        asyncio.create_task(self._pump(self.proc))

    async def stop(self) -> None:
        if not self.running:
            return
        assert self.proc is not None
        self.proc.terminate()
        try:
            await asyncio.wait_for(self.proc.wait(), timeout=8)
        except asyncio.TimeoutError:
            self.proc.kill()

    async def send_input(self, text: str) -> None:
        if self.running and self.proc and self.proc.stdin:
            self.proc.stdin.write((text + "\n").encode())
            await self.proc.stdin.drain()


crawler = Crawler()


class StartBody(BaseModel):
    site: str = ""            # "" = crawler default
    url: str = ""
    pages: int | None = None  # None = crawler default
    delay: float | None = None
    headless: bool = False


class InputBody(BaseModel):
    text: str = ""


@app.post("/api/crawler/start")
async def crawler_start(body: StartBody):
    if body.site not in ("", "seek", "linkedin"):
        raise HTTPException(400, "site must be empty, seek or linkedin")
    args: list[str] = []
    if body.url.strip():
        args.append(body.url.strip())
    elif body.site:
        args += ["--site", body.site]
    if body.pages is not None:
        args += ["--pages", str(max(1, body.pages))]
    if body.delay is not None:
        args += ["--delay", str(max(0.1, body.delay))]
    if body.headless:
        args.append("--headless")
    await crawler.start(args)
    return {"ok": True}


@app.post("/api/crawler/stop")
async def crawler_stop():
    await crawler.stop()
    return {"ok": True}


@app.post("/api/crawler/input")
async def crawler_input(body: InputBody):
    await crawler.send_input(body.text)
    return {"ok": True}


@app.get("/api/crawler/stream")
async def crawler_stream():
    q: asyncio.Queue = asyncio.Queue()

    async def gen():
        crawler.subs.add(q)
        try:
            yield _sse({"type": "state", "running": crawler.running})
            for line in list(crawler.log):
                yield _sse({"type": "line", "text": line})
            while True:
                try:
                    event = await asyncio.wait_for(q.get(), timeout=15)
                    yield _sse(event)
                except asyncio.TimeoutError:
                    yield ": keep-alive\n\n"
        finally:
            crawler.subs.discard(q)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache"})


def _sse(event: dict) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


# ── Frontend ──────────────────────────────────────────────────────────────────

@app.get("/")
def index():
    return FileResponse(WEB_DIR / "index.html")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8000)
