"""Local kill switch and audit verification.

The pause state is a file, not a database row, because the switch must work
when the model, the network, or the viewer is unavailable.  The API and the
CLI share this module so a pause taken from either one is the same pause.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from .db import Database

PAUSE_FILENAME = "PAUSED"


def default_base() -> Path:
    return Path(__file__).resolve().parent.parent


def pause_path(base: Path) -> Path:
    return Path(base) / "data" / PAUSE_FILENAME


def read_pause(base: Path) -> dict[str, Any] | None:
    """Return the pause record, or ``None`` when the system is running.

    An unreadable or malformed flag is reported as paused.  Failing closed is
    safer than treating a damaged kill switch as permission to proceed.
    """
    path = pause_path(base)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError:
        return {
            "paused": True,
            "reason": "pause flag is unreadable",
            "paused_at": None,
        }
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return {
            "paused": True,
            "reason": raw.strip()[:200] or "paused",
            "paused_at": None,
        }
    if isinstance(payload, dict):
        payload.setdefault("paused", True)
        payload.setdefault("reason", "")
        payload.setdefault("paused_at", None)
        return payload
    return {
        "paused": True,
        "reason": str(payload)[:200],
        "paused_at": None,
    }


def set_pause(
    base: Path,
    *,
    paused: bool = True,
    reason: str = "",
) -> dict[str, Any]:
    """Write or remove the pause flag atomically."""
    path = pause_path(base)
    if not paused:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return {"paused": False, "reason": reason.strip()[:500], "paused_at": None}

    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "paused": True,
        "reason": reason.strip()[:500],
        "paused_at": time.time(),
    }
    temporary = path.with_name(f"{path.name}.tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False),
        encoding="utf-8",
    )
    os.replace(temporary, path)
    return payload


def is_paused(base: Path) -> bool:
    return read_pause(base) is not None


def _record_audit(
    base: Path,
    action: str,
    state: dict[str, Any],
    reason: str,
) -> None:
    """Best-effort audit; a broken database must not block the kill switch."""
    database = Database(Path(base) / "data" / "ashra.db")
    if not database.path.exists():
        return
    try:
        database.record_audit(
            "autonomy",
            action,
            status="ok",
            actor="owner",
            reason_code=f"autonomy_{action}",
            evidence={"paused_at": state.get("paused_at")},
            detail={"reason": reason[:500]},
        )
    except Exception:  # pragma: no cover - the kill switch wins over logging
        pass


def main(argv: list[str] | None = None) -> int:
    """``python -m ashra.control <pause|resume|status|verify-audit>``."""
    parser = argparse.ArgumentParser(
        prog="python -m ashra.control",
        description="Pause A.S.H.R.A, resume it, or verify the audit chain.",
    )
    parser.add_argument(
        "action",
        choices=("pause", "resume", "status", "verify-audit"),
    )
    parser.add_argument("--reason", default="", help="Why the system is paused.")
    parser.add_argument(
        "--base",
        type=Path,
        default=default_base(),
        help="Project root that contains data/ (defaults to the repository).",
    )
    args = parser.parse_args(argv)
    base = Path(args.base).resolve()

    if args.action == "status":
        state = read_pause(base)
        if state is None:
            print("running")
            return 0
        print("paused")
        if state.get("reason"):
            print(state["reason"])
        return 0

    if args.action == "verify-audit":
        database = Database(base / "data" / "ashra.db")
        if not database.path.exists():
            print("no database")
            return 2
        result = database.verify_audit_chain()
        if result["ok"]:
            print(f"ok ({result['checked']} events)")
            return 0
        print(
            f"broken at {result['first_bad_id']}: {result['reason']} "
            f"after {result['checked']} events"
        )
        return 1

    reason = args.reason.strip()
    if args.action == "resume" and not reason:
        print("resume requires --reason", file=sys.stderr)
        return 2

    state = set_pause(
        base,
        paused=args.action == "pause",
        reason=reason,
    )
    _record_audit(base, args.action, state, reason)
    print("paused" if state["paused"] else "running")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
