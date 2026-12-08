#!/usr/bin/env python3
"""Private capsule: verify & dispatch 1v1 evidence-backed outreach emails.
Uses primary Resend (tariff@fastmesh.dev) with AgentMail fallback (clearing-desk@agentmail.to).
Enforces strict per-recipient dedup, zero secret echo, and logs into empire_bus/outreach_log.jsonl.
Accepts CLI flags or JSON on stdin (--stdin). Run `--help` for usage.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys
from typing import Any, Dict, List, Set

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from sovereign_tariff_fleet.outreach_and_clearing import dispatch_verified_email

BUS_DIR = REPO_ROOT / "empire_bus"
OUTREACH_LOG = BUS_DIR / "outreach_log.jsonl"
SELF_DOMAINS = frozenset({"fastmesh.dev", "agentmail.to"})


def _load_sent_emails() -> Set[str]:
    sent: Set[str] = set()
    if not OUTREACH_LOG.is_file():
        return sent
    for line in OUTREACH_LOG.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if rec.get("ok") and not rec.get("dry_run"):
            addr = str(rec.get("to_email") or "").strip().lower()
            if addr:
                sent.add(addr)
    return sent


def _append_log(record: Dict[str, Any]) -> None:
    BUS_DIR.mkdir(parents=True, exist_ok=True)
    with OUTREACH_LOG.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def main(argv: List[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="1v1 verified-evidence outreach dispatcher with dedup & audit log.")
    ap.add_argument("--stdin", action="store_true", help="Read JSON payload from stdin")
    ap.add_argument("--to", default="", help="Recipient email address")
    ap.add_argument("--subject", default="", help="Email subject")
    ap.add_argument("--body", default="", help="Plain-text email body")
    ap.add_argument("--body-file", default="", help="Path to plain-text body file")
    ap.add_argument("--track", default="general", help="Outreach track (sec_drawback|cbp_broker|sdvosb_prime|ftz_grantee)")
    ap.add_argument("--target-name", default="", help="Recipient organization or contact name")
    ap.add_argument("--evidence-ref", default="", help="Path or URL to verified evidence packet")
    ap.add_argument("--reply-to", default="clearing-desk@agentmail.to", help="Reply-To inbox monitored by check_inbox_replies.py")
    ap.add_argument("--prefer-rail", default="resend", choices=["resend", "agentmail"], help="Primary rail order (resend or agentmail)")
    ap.add_argument("--force-duplicate", action="store_true", help="Allow sending to an already-contacted recipient")
    ap.add_argument("--dry-run", action="store_true", help="Validate & compute idempotency hash without sending")
    args = ap.parse_args(argv)

    payload: Dict[str, Any] = {}
    if args.stdin:
        raw = sys.stdin.read().strip()
        if raw:
            payload = json.loads(raw)

    to_email = str(payload.get("to") or payload.get("to_email") or args.to).strip()
    subject = str(payload.get("subject") or args.subject).strip()
    body = str(payload.get("body") or payload.get("text_body") or args.body)
    if not body and args.body_file:
        body = Path(args.body_file).read_text(encoding="utf-8")
    body = body.strip()
    track = str(payload.get("track") or args.track).strip()
    target_name = str(payload.get("target_name") or args.target_name).strip()
    evidence_ref = str(payload.get("evidence_ref") or args.evidence_ref).strip()
    reply_to = str(payload.get("reply_to") or args.reply_to).strip()
    prefer_rail = str(payload.get("prefer_rail") or args.prefer_rail).strip()
    dry_run = bool(payload.get("dry_run") or args.dry_run)
    force_dup = bool(payload.get("force_duplicate") or args.force_duplicate)

    if not to_email or "@" not in to_email or not subject or len(body) < 40:
        print(json.dumps({"ok": False, "error": "invalid_to_subject_or_body_too_short"}, indent=2))
        return 1

    norm_to = to_email.lower()
    domain = norm_to.split("@", 1)[1]
    if not force_dup and not dry_run and norm_to in _load_sent_emails():
        print(json.dumps({"ok": False, "error": "duplicate_recipient_blocked", "to_email": norm_to}, indent=2))
        return 1

    idem_key = hashlib.sha256(f"{track}|{norm_to}|{subject}".encode("utf-8")).hexdigest()[:24]
    if dry_run:
        out = {
            "ok": True,
            "dry_run": True,
            "to_email": norm_to,
            "is_external_domain": domain not in SELF_DOMAINS,
            "track": track,
            "target_name": target_name,
            "reply_to": reply_to,
            "idempotency_key": idem_key,
            "body_chars": len(body),
            "evidence_ref": evidence_ref,
        }
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0

    res = dispatch_verified_email(
        to_email=to_email,
        subject=subject,
        text_body=body,
        idempotency_key=idem_key,
        reply_to=reply_to,
        prefer_rail=prefer_rail,
    )
    record = {
        "sent_at_utc": datetime.now(timezone.utc).isoformat(),
        "ok": bool(res.get("ok")),
        "dry_run": False,
        "track": track,
        "target_name": target_name,
        "to_email": norm_to,
        "domain": domain,
        "is_external_domain": domain not in SELF_DOMAINS,
        "subject": subject,
        "reply_to": reply_to,
        "evidence_ref": evidence_ref,
        "idempotency_key": idem_key,
        "rail_used": res.get("rail") or res.get("rail_used") or res.get("provider"),
        "from_email": res.get("from_email"),
        "message_id": res.get("message_id") or res.get("id"),
        "error": res.get("error") or res.get("reason") or (res.get("escalation_attempts")[-1].get("error") if res.get("escalation_attempts") else None),
    }
    _append_log(record)
    print(json.dumps({"dispatch": res, "log_record": record}, indent=2, ensure_ascii=False))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
