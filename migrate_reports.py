"""
migrate_reports.py — bring old reports up to the new format used by the web frontend.

Old reports come in two variations:

  A) First line "URL: <url with tracking params>", no summary line at the end.
  B) Bare first line, ending with a pipe-delimited summary line
     "date|region|type|location|company|pay|title|[url](url)".

Both are converted to the current layout:
  - first line is the bare canonical URL (no "URL:" prefix, no tracking params)
  - last line is the JSON record that the frontend reads

Reports that already end with a JSON record are left alone, so it is safe to
re-run. Report bodies are not otherwise changed.

Usage (run from the project folder, next to job_analyser.py):
    python migrate_reports.py --dry-run     # show what would change
    python migrate_reports.py               # migrate (originals copied to reports_backup/ first)
    python migrate_reports.py --no-backup
"""

import argparse
import json
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path

from job_analyser import _is_japanese, _job_summary_line, canonical_job_url

BASE_DIR = Path(__file__).parent
FOLDERS = ["strong_match", "possible", "no_match", "failed"]

_CHECKED_RE = re.compile(r"^Checked:\s*(\d{4})-(\d{2})-(\d{2})", re.M)
_PCT_RE     = re.compile(r"Skill match:.*?(\d+)%")
_TITLE_RE   = re.compile(r"^(.*)\s+—\s*(.*)$")
_PIPE_DATE  = re.compile(r"^\d{2}/\d{2}/\d{4}\|")
_PIPE_KEYS  = ["visited", "region", "work_type", "location", "company", "pay_rate"]


def clean_url(raw: str) -> str:
    """Strip 'URL:' prefix and markdown [text](url) wrapping, drop tracking params."""
    raw = raw.strip()
    m = re.search(r"\]\((https?://[^)\s]+)\)", raw)
    if m:
        raw = m.group(1)
    raw = re.sub(r"^URL:\s*", "", raw).strip("[]() ")
    return canonical_job_url(raw)


def parse_pipe_line(line: str) -> dict | None:
    """Legacy summary line -> record (also used for failed reports with no header)."""
    if not _PIPE_DATE.match(line):
        return None
    parts = line.split("|")
    if len(parts) < 8:
        return None
    rec = dict(zip(_PIPE_KEYS, (p.strip() for p in parts[:6])))
    rec["title"] = "|".join(parts[6:-1]).strip()
    rec["url"] = clean_url(parts[-1])
    rec["match"] = None
    return rec


def parse_header(lines: list[str]) -> dict | None:
    """Read title/company, location, job type and salary from the report header."""
    seps = [i for i, l in enumerate(lines) if l.startswith("━")]
    if not seps:
        return None
    block = [l.strip() for l in lines[seps[0] + 1:] if l.strip()][:2]
    if len(block) < 2 or block[1].startswith("━"):
        return None

    m = _TITLE_RE.match(block[0])
    title, company = (m.group(1).strip(), m.group(2).strip()) if m else (block[0], "")

    segs = [s.strip() for s in block[1].split("|")]
    location = segs[0] if segs else ""
    job_type = segs[1] if len(segs) > 1 else ""
    salary   = segs[2] if len(segs) > 2 else ""
    if salary.lower().startswith("salary n/a"):
        salary = ""
    return {"title": title, "company": company, "location": location,
            "job_type": job_type, "salary": salary}


def build_record(text: str, folder: str, mtime: float) -> tuple[str, dict]:
    """Return (canonical_url, record) for one old report."""
    lines = text.splitlines()
    first = next((l for l in lines if l.strip()), "")
    nonblank = [l.strip() for l in lines if l.strip()]
    last = nonblank[-1] if nonblank else ""

    legacy = parse_pipe_line(last)
    url = clean_url(first) if re.search(r"https?://", first) else (legacy or {}).get("url", "")

    header = parse_header(lines)
    if header:
        lang = "ja" if _is_japanese(" ".join(header.values())) else "en"
        raw = _job_summary_line(header, url, lang)
        if not raw.startswith("{"):
            sys.exit("job_analyser.py still produces the old pipe-delimited line — "
                     "apply the JSON patch to _job_summary_line first.")
        rec = json.loads(raw)
    elif legacy:
        rec = legacy
    else:
        rec = json.loads(_job_summary_line({}, url))

    # Visited date: the report's own "Checked" stamp, else the legacy line, else file time
    m = _CHECKED_RE.search(text)
    if m:
        rec["visited"] = f"{m.group(3)}/{m.group(2)}/{m.group(1)}"
    elif legacy and legacy.get("visited"):
        rec["visited"] = legacy["visited"]
    else:
        rec["visited"] = datetime.fromtimestamp(mtime).strftime("%d/%m/%Y")

    # Skill match: only meaningful for reports that actually have a score
    pm = _PCT_RE.search(text)
    rec["match"] = int(pm.group(1)) if (pm and folder != "failed") else None
    rec["url"] = url or "-"
    return url, rec


def migrate_file(path: Path, folder: str) -> str | None:
    """Return the new file text, or None if the report is already up to date."""
    text = path.read_text(encoding="utf-8", errors="replace")
    nonblank = [l for l in text.splitlines() if l.strip()]
    if not nonblank:
        return None

    last = nonblank[-1].strip()
    if last.startswith("{"):
        try:
            if "visited" in json.loads(last):
                return None
        except json.JSONDecodeError:
            pass

    url, rec = build_record(text, folder, path.stat().st_mtime)

    body = text.rstrip().splitlines()
    if parse_pipe_line(body[-1].strip()):          # drop the legacy summary line
        body = body[:-1]
    # first non-blank line is the URL line (variation A has a "URL: " prefix)
    for i, l in enumerate(body):
        if l.strip():
            if re.search(r"https?://", l):
                body[i] = url
            break
    return "\n".join(body).rstrip() + "\n" + json.dumps(rec, ensure_ascii=False)


def main() -> None:
    ap = argparse.ArgumentParser(description="Migrate old reports to the JSON summary format.")
    ap.add_argument("--reports", type=Path, default=BASE_DIR / "reports")
    ap.add_argument("--dry-run", action="store_true", help="show changes without writing")
    ap.add_argument("--no-backup", action="store_true", help="do not copy originals to reports_backup/")
    args = ap.parse_args()

    backup_root = BASE_DIR / "reports_backup"
    changed = skipped = 0
    for folder in FOLDERS:
        d = args.reports / folder
        if not d.is_dir():
            continue
        for path in sorted(d.glob("*.txt")):
            try:
                new_text = migrate_file(path, folder)
            except Exception as exc:                      # keep going on a bad file
                print(f"  ✗ {folder}/{path.name}: {exc}")
                continue
            if new_text is None:
                skipped += 1
                continue
            changed += 1
            print(f"  {'would update' if args.dry_run else 'updated'}  {folder}/{path.name}")
            print(f"      {new_text.splitlines()[-1]}")
            if args.dry_run:
                continue
            if not args.no_backup:
                dest = backup_root / folder / path.name
                dest.parent.mkdir(parents=True, exist_ok=True)
                if not dest.exists():
                    shutil.copy2(path, dest)
            path.write_text(new_text, encoding="utf-8")

    verb = "would be updated" if args.dry_run else "updated"
    print(f"\n{changed} report(s) {verb}, {skipped} already up to date.")


if __name__ == "__main__":
    main()
