"""Paid Sol batches. State lives outside the disposable nightly worktree."""

import fcntl
import hashlib
import json
import logging
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from patristica.embedders import env_key
from scripts.embed_eval.translate import MODELS, openai_schema

ROOT = Path(__file__).resolve().parents[2]
STATE = ROOT / ".git/nightly-batches"
API = "https://api.openai.com/v1"
ENDPOINT = "/v1/chat/completions"
LIMIT = 5_000_000  # microdollars per authorized night
log = logging.getLogger(__name__)


def save(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(path)


def state_path(work):
    return STATE / (hashlib.sha256(work.encode()).hexdigest() + ".json")


def reserve(path, work, digest, amount, now=None, *, keys=()):
    """Serialize reservations before submission, including failed/ambiguous POSTs."""
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if path.exists():
            state = json.loads(path.read_text())
            if state["digest"] != digest:
                raise RuntimeError(f"Batch input changed for {work}. Inspect {path}")
            if not state.get("id"):
                raise RuntimeError(f"Unconfirmed submission. Reconcile {path} before retrying")
            return state
        night = os.environ.get("NIGHTLY_BATCH_DATE")
        now = now or datetime.now(ZoneInfo("America/Chicago"))
        start = (now - timedelta(hours=12)).date().isoformat()
        if not night or night != start or (6, 30) <= (now.hour, now.minute) < (12, 0):
            raise RuntimeError("No active paid batch window")
        if (ROOT / ".git/nightly-batch-date").read_text().strip() != night:
            raise RuntimeError("Paid night is not enabled")
        used = sum(item["reserved"] for item in
                   (json.loads(p.read_text()) for p in STATE.glob("*.json"))
                   if item["night"] == night)
        if used + amount > LIMIT:
            raise RuntimeError("Nightly Batch API budget reached. Stop submitting works")
        save(path, dict(work=work, digest=digest, night=night, reserved=amount, keys=list(keys)))
        return None


def collect(http, work, system, prompts, schema):
    """One batch per work. Re-poll the same ID on restart, even after midnight."""
    headers = {"Authorization": "Bearer " + env_key("OPENAI_API_KEY", ROOT / ".env")}
    rows = []
    for key, prompt in prompts.items():
        body = {"model": MODELS["batch-sol"].model_id, "max_completion_tokens": 32000,
                "messages": [{"role": "system", "content": system},
                             {"role": "user", "content": prompt}],
                "response_format": {"type": "json_schema", "json_schema": {
                    "name": schema.__name__, "strict": True, "schema": openai_schema(schema)}}}
        rows.append(json.dumps(dict(custom_id=key, method="POST", url=ENDPOINT, body=body),
                               ensure_ascii=False))
    payload = ("\n".join(rows) + "\n").encode()
    digest = hashlib.sha256(payload).hexdigest()
    path = state_path(work)
    # At $1/M input and $5/M output, reserve one input token per serialized
    # byte plus framing, and the full completion limit. Avoid long-context pricing.
    if any(len(row.encode()) > 240000 for row in rows):
        raise ValueError("Oversized nightly batch request")
    amount = len(payload) + (4096 + 5 * 32000) * len(rows)
    state = reserve(path, work, digest, amount, keys=prompts)
    if state is None:
        try:
            upload = http.post(API + "/files", headers=headers, data={"purpose": "batch"},
                               files={"file": ("work.jsonl", payload, "application/jsonl")})
            file_id = upload.raise_for_status().json()["id"]
        except Exception:
            path.unlink()  # No billable batch creation attempted.
            raise
        state = json.loads(path.read_text())
        state["file"] = file_id
        save(path, state)
        response = http.post(API + "/batches", headers=headers, json={
            "input_file_id": file_id, "endpoint": ENDPOINT, "completion_window": "24h"})
        state["id"] = response.raise_for_status().json()["id"]
        save(path, state)
    batch_id = state["id"]
    log.info("%s: %s, reserved $%.3f", work, batch_id, state["reserved"] / 1e6)
    for attempt in range(5):
        if attempt:
            time.sleep(30)
        job = http.get(f"{API}/batches/{batch_id}", headers=headers).raise_for_status().json()
        if job["status"] in {"completed", "failed", "expired", "cancelled"}:
            break
    else:
        raise RuntimeError(f"Batch pending: {batch_id}. Repeat the same command to collect")
    if not job.get("output_file_id"):
        raise RuntimeError(f"Batch {batch_id} {job['status']}, errors: {job.get('error_file_id')}")
    output = http.get(f"{API}/files/{job['output_file_id']}/content", headers=headers)
    results = {}
    for line in output.raise_for_status().text.splitlines():
        row = json.loads(line)
        key = row["custom_id"]
        if key not in prompts or key in results:
            raise ValueError("Unexpected batch custom_id")
        resp = row.get("response")
        if resp and resp["status_code"] == 200:
            results[key] = resp["body"]
    if len(results) == len(rows):
        # Reconcile only fully accounted batches. A failed row keeps its reservation.
        state["reserved"] = sum(r["usage"]["prompt_tokens"] + 5 * r["usage"]["completion_tokens"]
                                for r in results.values())
        state["status"] = job["status"]
        save(path, state)
    return results
