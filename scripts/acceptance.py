#!/usr/bin/env python3
"""Acceptance check for a *running* BeeBreezy service.

Unlike the unit tests (mocked, logic only), this talks to the real Firestore the
Pi is writing to and asserts observable, end-to-end outcomes. It is a black-box
check: it reads the robot doc and (optionally) writes a command the way the app
would, then verifies the service reacted.

Run it on the Pi (or anywhere with GCP credentials) while the service is up:

    python -m backend.main                      # in one terminal
    python scripts/acceptance.py --command      # in another

Exit code 0 = every check passed; 1 = at least one failed. Configuration is read
from the same env vars as the service (GCP_PROJECT_ID, ROBOT_ID), overridable by
flags. Needs GOOGLE_APPLICATION_CREDENTIALS set, like the service.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import datetime, timezone

TERMINAL = {"done", "rejected", "expired", "failed"}


def _age_seconds(ts) -> float:
    """Seconds between a Firestore timestamp and now (UTC)."""
    return (datetime.now(timezone.utc) - ts).total_seconds()


def check_robot_live(db, robot_path: str, freshness_s: float) -> tuple[bool, str]:
    snap = db.document(robot_path).get()
    if not snap.exists:
        return False, f"{robot_path} does not exist — is the service running?"
    updated = snap.get("updated_at")
    if updated is None:
        return False, "robot doc has no updated_at yet"
    age = _age_seconds(updated)
    return age <= freshness_s, f"updated_at is {age:.1f}s old (want <= {freshness_s:g}s)"


def check_telemetry_fresh(db, robot_path: str, freshness_s: float) -> tuple[bool, str]:
    from google.cloud import firestore  # type: ignore

    q = (
        db.collection(f"{robot_path}/telemetry")
        .order_by("created_at", direction=firestore.Query.DESCENDING)
        .limit(1)
    )
    docs = list(q.stream())
    if not docs:
        return False, "no telemetry history docs found"
    age = _age_seconds(docs[0].get("created_at"))
    return age <= freshness_s, f"latest telemetry is {age:.1f}s old (want <= {freshness_s:g}s)"


def check_command_round_trip(db, robot_path: str, cmd_type: str, timeout_s: float) -> tuple[bool, str]:
    """Write a pending command like the app does, wait for a terminal status."""
    from google.cloud import firestore  # type: ignore

    ref = db.collection(f"{robot_path}/commands").document()
    ref.set({"type": cmd_type, "status": "pending", "created_at": firestore.SERVER_TIMESTAMP})

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        data = ref.get().to_dict() or {}
        status = data.get("status")
        if status in TERMINAL:
            ok = status == "done"
            return ok, f"{cmd_type} -> {status} ({data.get('message', '')})"
        time.sleep(0.3)
    return False, f"{cmd_type} still pending after {timeout_s:g}s (is the listener running?)"


def main() -> int:
    parser = argparse.ArgumentParser(description="BeeBreezy acceptance check")
    parser.add_argument("--project", default=os.environ.get("GCP_PROJECT_ID"))
    parser.add_argument("--robot-id", default=os.environ.get("ROBOT_ID", "bee-01"))
    parser.add_argument("--freshness", type=float, default=5.0, help="max age for the robot doc (s)")
    parser.add_argument("--telemetry-freshness", type=float, default=15.0, help="max age for telemetry (s)")
    parser.add_argument("--timeout", type=float, default=10.0, help="command round-trip timeout (s)")
    parser.add_argument("--command", action="store_true",
                        help="also write a STOP then START command (drives the robot) and verify both")
    args = parser.parse_args()

    if not args.project:
        print("error: set GCP_PROJECT_ID or pass --project", file=sys.stderr)
        return 2

    from google.cloud import firestore  # type: ignore

    db = firestore.Client(project=args.project)
    robot_path = f"robots/{args.robot_id}"
    print(f"Acceptance check: project={args.project} robot={args.robot_id}\n")

    checks: list[tuple[str, tuple[bool, str]]] = [
        ("robot doc is live", check_robot_live(db, robot_path, args.freshness)),
        ("telemetry is fresh", check_telemetry_fresh(db, robot_path, args.telemetry_freshness)),
    ]
    if args.command:
        # STOP then START, so the robot ends up back in its normal behaviour.
        checks.append(("command round-trip (STOP)",
                       check_command_round_trip(db, robot_path, "STOP", args.timeout)))
        checks.append(("command round-trip (START)",
                       check_command_round_trip(db, robot_path, "START", args.timeout)))

    all_ok = True
    for name, (ok, detail) in checks:
        print(f"  {'✓' if ok else '✗'} {name}: {detail}")
        all_ok = all_ok and ok

    print("\n" + ("PASS — service is healthy" if all_ok else "FAIL — see above"))
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
