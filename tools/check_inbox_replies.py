#!/usr/bin/env python3
"""Private capsule: live third-party ground-truth ledger auditor.
Reads AgentMail inbox (non-self-domain stranger replies), Base Mainnet USDC balance,
Creem live transactions/orders, GitHub external PR statuses, and local outreach log.
Updates empire_bus/LIVE_LEDGER.json atomically with zero secret echoing. Run `--help` for usage.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, Optional
import urllib.error
import urllib.request

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from sovereign_tariff_fleet.outreach_and_clearing import _resolve_creem_api_key

BUS_DIR = REPO_ROOT / "empire_bus"
LEDGER_PATH = BUS_DIR / "LIVE_LEDGER.json"
OUTREACH_LOG = BUS_DIR / "outreach_log.jsonl"
VAULT_DB = Path("/Users/a1-6/.causal-store-v2/register_anything_vault.db")
AGENTMAIL_KEY_PATH = Path("/Users/a1-6/.causal-store-v2/agentmail_send_key")
AGENTMAIL_INBOX = "clearing-desk@agentmail.to"
BASE_USDC_CONTRACT = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
BASE_PAY_TO = "0x3A12566500467fa34987BB54791E450680Aa4d7B"
SELF_DOMAINS = frozenset({"fastmesh.dev", "agentmail.to", "resend.dev", "resend.com"})
DEADLINE_UTC = "2026-12-12T06:30:00Z"


def _http_json(url: str, *, headers: Optional[Dict[str, str]] = None, payload: Any = None, timeout: float = 12.0) -> Any:
    hdrs = {"User-Agent": "sovereign-tariff-empire-ledger/3.0", "Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", errors="replace")[:200]
        finally:
            exc.close()
        raise RuntimeError(f"HTTP {exc.code}: {body}") from exc


def _read_vault_secret(keywords: List[str]) -> str:
    if not VAULT_DB.is_file():
        return ""
    try:
        conn = sqlite3.connect(f"file:{VAULT_DB}?mode=ro", uri=True)
        cur = conn.cursor()
        tables = [r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
        for tbl in tables:
            cols = [r[1] for r in cur.execute(f"PRAGMA table_info({tbl})").fetchall()]
            key_col = next((c for c in cols if c.lower() in ("key", "name", "provider", "service", "service_name", "env_var", "credential_name")), None)
            val_col = next((c for c in cols if c.lower() in ("value", "secret", "token", "api_key", "credential_value", "secret_value")), None)
            if not key_col or not val_col:
                continue
            for k, v in cur.execute(f"SELECT {key_col}, {val_col} FROM {tbl}").fetchall():
                ks = str(k or "").lower()
                vs = str(v or "").strip()
                if vs and any(w in ks for w in keywords):
                    conn.close()
                    return vs
        conn.close()
    except Exception:
        return ""
    return ""


def _check_agentmail_replies() -> Dict[str, Any]:
    key = os.environ.get("AGENTMAIL_API_KEY", "").strip()
    if not key and AGENTMAIL_KEY_PATH.is_file():
        key = AGENTMAIL_KEY_PATH.read_text(encoding="utf-8", errors="replace").strip()
    if not key:
        key = _read_vault_secret(["agentmail"])
    if not key:
        return {"ok": False, "error": "agentmail_key_missing", "stranger_replies": []}
    try:
        data = _http_json(
            f"https://api.agentmail.to/v0/inboxes/{AGENTMAIL_INBOX}/messages?limit=50",
            headers={"Authorization": f"Bearer {key}"},
        )
        msgs = data.get("messages") if isinstance(data, dict) else (data if isinstance(data, list) else [])
        stranger_replies: List[Dict[str, Any]] = []
        for m in msgs:
            if not isinstance(m, dict):
                continue
            sender = str(m.get("from") or m.get("from_") or m.get("sender") or "").lower()
            domain = sender.split("@")[-1].strip("> ") if "@" in sender else ""
            is_self = any(domain == sd or domain.endswith("." + sd) for sd in SELF_DOMAINS)
            if domain and not is_self:
                stranger_replies.append({
                    "message_id": m.get("message_id") or m.get("id"),
                    "thread_id": m.get("thread_id"),
                    "from": sender,
                    "domain": domain,
                    "subject": m.get("subject"),
                    "timestamp": m.get("timestamp") or m.get("created_at"),
                    "preview": str(m.get("preview") or m.get("text") or "")[:200],
                })
        return {"ok": True, "total_messages": len(msgs), "stranger_replies": stranger_replies}
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:160], "stranger_replies": []}


def _check_base_usdc_balance() -> Dict[str, Any]:
    padded = BASE_PAY_TO.lower().replace("0x", "").rjust(64, "0")
    call_data = "0x70a08231" + padded
    for rpc in ("https://mainnet.base.org", "https://base.llamarpc.com"):
        try:
            resp = _http_json(
                rpc,
                payload={"jsonrpc": "2.0", "id": 1, "method": "eth_call", "params": [{"to": BASE_USDC_CONTRACT, "data": call_data}, "latest"]},
            )
            hex_val = resp.get("result")
            if isinstance(hex_val, str) and hex_val.startswith("0x"):
                raw_units = int(hex_val, 16)
                return {"ok": True, "rpc": rpc, "wallet": BASE_PAY_TO, "usdc_balance": round(raw_units / 1_000_000.0, 6)}
        except Exception:
            continue
    return {"ok": False, "wallet": BASE_PAY_TO, "usdc_balance": None}


def _check_creem_orders() -> Dict[str, Any]:
    key = os.environ.get("CREEM_API_KEY", "").strip() or _resolve_creem_api_key() or _read_vault_secret(["creem_api_key", "creem_live", "creem"])
    if not key:
        return {"ok": False, "error": "creem_key_missing", "tariff_orders_usd": 0.0, "orders": []}
    try:
        data = _http_json(
            "https://api.creem.io/v1/transactions/search?page_size=25",
            headers={"x-api-key": key},
        )
        items = data.get("items") if isinstance(data, dict) else []
        tariff_pids = {
            "prod_1AySzLcSS153wW0AF8tqIN",
            "prod_4nIUIxJg4hCePixhoHuxxr",
            "prod_5pzOjA45vo2fnRVxGJnkuD",
            "prod_1cDTrmoUWr9YfVzLLLhZjD",
            "prod_6GldoC4Con1vRWL4yx2ofr",
            "prod_1w9WEYAaHtpp8WQ9Xr1MXS",
        }
        matched = []
        total_usd = 0.0
        for it in items or []:
            if not isinstance(it, dict):
                continue
            pid = str(it.get("product") or it.get("product_id") or "")
            status = str(it.get("status") or "").lower()
            if pid in tariff_pids and status in ("paid", "completed", "succeeded"):
                amt = float(it.get("amount") or 0) / 100.0
                total_usd += amt
                matched.append({"id": it.get("id"), "product_id": pid, "amount_usd": amt, "status": status})
        return {"ok": True, "total_transactions_scanned": len(items or []), "tariff_orders_usd": round(total_usd, 2), "orders": matched}
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:160], "tariff_orders_usd": 0.0, "orders": []}


TRACKED_TARIFF_PRS = [
    ("tolkonepiu/best-of-mcp-servers", 1039),
    ("punkpeye/awesome-remote-mcp-servers", 7663),
    ("TensorBlock/awesome-mcp-servers", 8653),
    ("Sagargupta16/awesome-mcp-servers", 858),
    ("toolsdk-ai/toolsdk-mcp-registry", 1924),
    ("rolandfarkasCOM/awesome-agentic-web", 9),
    ("davila7/claude-code-templates", 1965),
    ("AIAnytime/Awesome-MCP-Servers", 999),
    ("BlockRunAI/awesome-finance-mcp", 225),
    ("soxoj/awesome-osint-mcp-servers", 256),
    ("mcpHQ/awesome-mcp-servers", 1395),
    ("MobinX/awesome-mcp-list", 1823),
    ("yzfly/Awesome-MCP-ZH", 1404),
]


def _check_external_prs() -> Dict[str, Any]:
    """Audit tracked external tariff OSS PRs via GitHub REST API (5,000 req/hr, avoids Search API 403)."""
    ext = []
    merged = []
    errors = []
    for repo, num in TRACKED_TARIFF_PRS:
        try:
            cp = subprocess.run(
                ["gh", "api", f"repos/{repo}/pulls/{num}", "--jq", "{number,title,state,merged_at,html_url}"],
                text=True,
                capture_output=True,
                timeout=12,
            )
            if cp.returncode != 0:
                errors.append(f"{repo}#{num}: {cp.stderr.strip()[:80]}")
                continue
            r = json.loads(cp.stdout or "{}")
            is_merged = bool(r.get("merged_at"))
            state = "MERGED" if is_merged else str(r.get("state") or "").upper()
            item = {
                "repo": repo,
                "number": r.get("number") or num,
                "title": r.get("title"),
                "state": state,
                "merged_at": r.get("merged_at"),
                "url": r.get("html_url") or f"https://github.com/{repo}/pull/{num}",
            }
            ext.append(item)
            if is_merged:
                merged.append(item)
        except Exception as exc:
            errors.append(f"{repo}#{num}: {str(exc)[:80]}")
    return {
        "ok": len(ext) > 0,
        "external_prs": ext,
        "merged_external_prs": merged,
        "errors": errors[:5],
    }


def _summarize_outreach_log() -> Dict[str, Any]:
    sent = []
    if OUTREACH_LOG.is_file():
        for line in OUTREACH_LOG.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
                if rec.get("ok") and not rec.get("dry_run") and rec.get("is_external_domain"):
                    sent.append({
                        "sent_at_utc": rec.get("sent_at_utc"),
                        "track": rec.get("track"),
                        "target_name": rec.get("target_name"),
                        "domain": rec.get("domain"),
                        "subject": rec.get("subject"),
                        "rail_used": rec.get("rail_used"),
                    })
            except ValueError:
                continue
    return {"external_1v1_sent_count": len(sent), "recent_sent": sent[-20:]}


def main(argv: List[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Audit third-party ground-truth ledgers and update empire_bus/LIVE_LEDGER.json.")
    ap.add_argument("--no-write", action="store_true", help="Print ledger JSON without updating disk")
    args = ap.parse_args(argv)

    inbox = _check_agentmail_replies()
    usdc = _check_base_usdc_balance()
    creem = _check_creem_orders()
    prs = _check_external_prs()
    outreach = _summarize_outreach_log()

    ledger = {
        "schema_version": "empire-live-ledger/1.0",
        "updated_at_utc": datetime.now(timezone.utc).isoformat(),
        "deadline_utc": DEADLINE_UTC,
        "targets_72h": {
            "non_self_domain_stranger_replies_min": 3,
            "merged_external_oss_prs_min": 1,
            "third_party_cash_usd_min": 295.0,
        },
        "ground_truth": {
            "stranger_replies_count": len(inbox.get("stranger_replies") or []),
            "merged_external_prs_count": len(prs.get("merged_external_prs") or []),
            "open_external_prs_count": len([p for p in (prs.get("external_prs") or []) if str(p.get("state") or "").upper() == "OPEN"]),
            "creem_tariff_orders_usd": creem.get("tariff_orders_usd", 0.0),
            "base_usdc_wallet_balance": usdc.get("usdc_balance"),
            "external_1v1_emails_sent": outreach["external_1v1_sent_count"],
        },
        "inbox": inbox,
        "base_usdc": usdc,
        "creem": creem,
        "external_github_prs": prs,
        "outreach_summary": outreach,
    }

    if not args.no_write:
        BUS_DIR.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(BUS_DIR), prefix=".tmp_ledger_", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(ledger, fh, indent=2, ensure_ascii=False)
                fh.write("\n")
            os.replace(tmp, LEDGER_PATH)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    print(json.dumps(ledger, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
