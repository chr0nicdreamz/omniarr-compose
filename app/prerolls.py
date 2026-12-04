from datetime import date
from pathlib import Path
import sqlite3
import subprocess
from typing import Optional

from fastapi import APIRouter, HTTPException
from PIL import Image, ImageDraw, ImageFont
from pydantic import BaseModel

router = APIRouter(prefix="/api/prerolls", tags=["prerolls"])

DB_PATH = Path("/app/config/omniarr.db")
PREROLL_DIR = Path("/mnt/plex_e/Prerolls")


class PrerollScheduleIn(BaseModel):
    id: Optional[int] = None
    name: str
    file_paths: str
    schedule_type: str = "default"
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    month_day: Optional[int] = None
    priority: int = 100
    enabled: bool = True


class PrerollGenerateIn(BaseModel):
    title: str
    subtitle: str = "Now Featuring"
    filename: str = "custom_preroll.mp4"
    duration_sec: int = 5
    bg_color: str = "#0d1326"
    accent_color: str = "#4f6df5"
    schedule_name: Optional[str] = None


def _conn() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS preroll_schedules (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            file_paths TEXT NOT NULL,
            schedule_type TEXT NOT NULL DEFAULT 'default',
            start_date TEXT,
            end_date TEXT,
            month_day INTEGER,
            priority INTEGER NOT NULL DEFAULT 100,
            enabled INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_preroll_schedules_enabled_priority
            ON preroll_schedules (enabled, priority DESC, id ASC)
        """
    )
    return conn


@router.get("")
def list_prerolls():
    with _conn() as conn:
        rows = conn.execute(
            "SELECT * FROM preroll_schedules ORDER BY priority DESC, id ASC"
        ).fetchall()
        return {"schedules": [dict(r) for r in rows]}


@router.post("")
def upsert_preroll(payload: PrerollScheduleIn):
    with _conn() as conn:
        if payload.id:
            conn.execute(
                """
                UPDATE preroll_schedules
                SET name=?, file_paths=?, schedule_type=?, start_date=?, end_date=?,
                    month_day=?, priority=?, enabled=?, updated_at=datetime('now')
                WHERE id=?
                """,
                (
                    payload.name.strip(),
                    payload.file_paths.strip(),
                    payload.schedule_type,
                    payload.start_date,
                    payload.end_date,
                    payload.month_day,
                    payload.priority,
                    1 if payload.enabled else 0,
                    payload.id,
                ),
            )
            row_id = payload.id
        else:
            cur = conn.execute(
                """
                INSERT INTO preroll_schedules
                    (name, file_paths, schedule_type, start_date, end_date, month_day, priority, enabled)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    payload.name.strip(),
                    payload.file_paths.strip(),
                    payload.schedule_type,
                    payload.start_date,
                    payload.end_date,
                    payload.month_day,
                    payload.priority,
                    1 if payload.enabled else 0,
                ),
            )
            row_id = cur.lastrowid
        conn.commit()
        row = conn.execute("SELECT * FROM preroll_schedules WHERE id=?", (row_id,)).fetchone()
        return {"ok": True, "schedule": dict(row)}


@router.delete("/{schedule_id}")
def delete_preroll(schedule_id: int):
    with _conn() as conn:
        cur = conn.execute("DELETE FROM preroll_schedules WHERE id=?", (schedule_id,))
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Schedule not found")
        return {"ok": True, "deleted_id": schedule_id}


@router.post("/generate")
def generate_preroll_video(payload: PrerollGenerateIn):
    PREROLL_DIR.mkdir(parents=True, exist_ok=True)
    safe_name = Path(payload.filename).name
    if not safe_name.lower().endswith(".mp4"):
        safe_name += ".mp4"

    frame_path = PREROLL_DIR / f".{safe_name}.png"
    out_path = PREROLL_DIR / safe_name

    img = Image.new("RGB", (1920, 1080), payload.bg_color)
    draw = ImageDraw.Draw(img)
    draw.rectangle([160, 280, 1760, 290], fill=payload.accent_color)

    font_lg = ImageFont.load_default(size=84)
    font_sm = ImageFont.load_default(size=42)
    draw.text((160, 340), payload.title[:80], fill="#ffffff", font=font_lg)
    draw.text((160, 460), payload.subtitle[:120], fill="#b8c4e0", font=font_sm)
    img.save(frame_path)

    dur = max(2, min(30, int(payload.duration_sec)))
    cmd = [
        "ffmpeg", "-y",
        "-loop", "1", "-t", str(dur), "-i", str(frame_path),
        "-f", "lavfi", "-t", str(dur), "-i", "anullsrc=r=48000:cl=stereo",
        "-vf", "scale=1920:1080,format=yuv420p",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
        "-c:a", "aac", "-b:a", "192k",
        "-movflags", "+faststart",
        str(out_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    frame_path.unlink(missing_ok=True)
    if proc.returncode != 0:
        raise HTTPException(status_code=500, detail=f"FFmpeg failed: {proc.stderr[-400:]}")

    if payload.schedule_name:
        upsert_preroll(
            PrerollScheduleIn(
                name=payload.schedule_name,
                file_paths=str(out_path),
                schedule_type="always",
                priority=200,
                enabled=True,
            )
        )

    return {"ok": True, "path": str(out_path)}


@router.get("/active-paths")
def resolve_active_preroll_paths(target_date: Optional[str] = None):
    today = date.fromisoformat(target_date) if target_date else date.today()
    iso_today = today.isoformat()

    with _conn() as conn:
        rows = conn.execute(
            "SELECT * FROM preroll_schedules WHERE enabled=1 ORDER BY priority DESC, id ASC"
        ).fetchall()

    matched_paths: list[str] = []
    seen: set[str] = set()

    for r in rows:
        stype = r["schedule_type"]
        active = False
        if stype == "always":
            active = True
        elif stype == "date_range" and r["start_date"] and r["end_date"]:
            active = r["start_date"] <= iso_today <= r["end_date"]
        elif stype == "monthly" and r["month_day"]:
            active = today.day == int(r["month_day"])
        elif stype == "default" and not matched_paths:
            active = True

        if active:
            for p in (r["file_paths"] or "").split(";"):
                clean = p.strip()
                if clean and clean not in seen:
                    seen.add(clean)
                    matched_paths.append(clean)

    return {
        "date": iso_today,
        "paths": matched_paths,
        "plex_preroll_string": ";".join(matched_paths),
    }
