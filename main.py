
import os
import json
import time
import datetime as dt
from typing import Any, Dict, Optional, Tuple, List

import requests
from flask import Request, make_response

from google.cloud import bigquery

# ---- Config via env vars ----
PROJECT_ID = os.getenv("GCP_PROJECT") or os.getenv("GOOGLE_CLOUD_PROJECT")
BQ_DATASET = os.getenv("BQ_DATASET", "clickup")
BQ_TABLE = os.getenv("BQ_TABLE", "appointments")
CLICKUP_TOKEN = os.getenv("CLICKUP_TOKEN")  # Prefer using a permanent ClickUp token or an OAuth access token
CLICKUP_OAUTH_CODE = os.getenv("CLICKUP_OAUTH_CODE")  # Optional: one-time exchange to get an access token
CLICKUP_CLIENT_ID = os.getenv("CLICKUP_CLIENT_ID")
CLICKUP_CLIENT_SECRET = os.getenv("CLICKUP_CLIENT_SECRET")

# If you must exchange a code for a token at cold start (not recommended for long-term),
# we'll do it once if CLICKUP_TOKEN is missing and code/creds exist.
def maybe_exchange_code_for_token() -> Optional[str]:
    if CLICKUP_TOKEN:
        return CLICKUP_TOKEN
    if not (CLICKUP_OAUTH_CODE and CLICKUP_CLIENT_ID and CLICKUP_CLIENT_SECRET):
        return None
    try:
        resp = requests.post(
            "https://api.clickup.com/api/v2/oauth/token",
            json={
                "code": CLICKUP_OAUTH_CODE,
                "client_id": CLICKUP_CLIENT_ID,
                "client_secret": CLICKUP_CLIENT_SECRET,
            },
            headers={"accept": "application/json", "content-type": "application/json"},
            timeout=20,
        )
        resp.raise_for_status()
        data = resp.json()
        return data.get("access_token")
    except Exception as e:
        print(f"[WARN] OAuth code exchange failed: {e}")
        return None

ACCESS_TOKEN = maybe_exchange_code_for_token()

# ---- Helpers ----
def ms_to_utc_iso(ms_str: Optional[str]) -> Optional[str]:
    if not ms_str:
        return None
    try:
        ms_int = int(ms_str)
        return dt.datetime.utcfromtimestamp(ms_int / 1000.0).replace(tzinfo=dt.timezone.utc).isoformat()
    except Exception:
        return None

def get_clickup_task(task_id: str) -> Dict[str, Any]:
    token = ACCESS_TOKEN or CLICKUP_TOKEN
    if not token:
        raise RuntimeError("No ClickUp token available. Set CLICKUP_TOKEN or configure OAuth exchange env vars.")
    url = f"https://api.clickup.com/api/v2/task/{task_id}"
    # Request only the custom fields we care about to reduce payload size
    params = [
        ("custom_fields", "ISA"),
        ("custom_fields", "Appointment Type"),
    ]
    headers = {
        "accept": "application/json",
        "Authorization": token,  # ClickUp accepts either "pk_xxx" or full bearer token
    }
    r = requests.get(url, headers=headers, params=params, timeout=30)
    r.raise_for_status()
    return r.json()

def _first(iterable, predicate):
    for x in iterable:
        if predicate(x):
            return x
    return None

def extract_fields(task: Dict[str, Any]) -> Dict[str, Any]:
    # Required: date_created (ms -> TIMESTAMP), ISA, Appointment Type
    date_created_iso = ms_to_utc_iso(task.get("date_created"))
    custom_fields: List[Dict[str, Any]] = task.get("custom_fields", []) or []

    # --- Appointment Type (drop_down): return orderindex as the value,
    #     plus useful extras (option name and id) for analytics.
    appt_cf = _first(custom_fields, lambda cf: cf.get("name") == "Appointment Type" and cf.get("type") == "drop_down")
    appointment_type_index = None
    appointment_type_name = None
    appointment_type_id = None

    if appt_cf:
        # In ClickUp API v2, drop_down.value is the option's orderindex (int) when "new_drop_down" is enabled,
        # otherwise value may be the option id; we handle both.
        val = appt_cf.get("value")
        options = ((appt_cf.get("type_config") or {}).get("options")) or []
        # Try to resolve by orderindex directly
        if isinstance(val, int):
            appointment_type_index = val
            match = _first(options, lambda o: o.get("orderindex") == val)
            if match:
                appointment_type_name = match.get("name")
                appointment_type_id = match.get("id")
        else:
            # Fallback: if value is an option id
            match = _first(options, lambda o: o.get("id") == val)
            if match:
                appointment_type_id = match.get("id")
                appointment_type_name = match.get("name")
                appointment_type_index = match.get("orderindex")

    # --- ISA:
    # Priority 1: short_text "ISA"
    isa_short = _first(custom_fields, lambda cf: cf.get("name") == "ISA" and cf.get("type") == "short_text")
    # Fallback A: drop_down "ISA" -> return selected option name (and id/index for completeness)
    isa_dropdown = _first(custom_fields, lambda cf: cf.get("name") == "ISA" and cf.get("type") == "drop_down")
    # Fallback B: labels "ISA" -> return selected option id(s)
    isa_labels = _first(custom_fields, lambda cf: cf.get("name") == "ISA" and cf.get("type") == "labels")

    isa_value = None
    isa_source = None
    isa_option_id = None
    isa_option_index = None

    if isa_short and isa_short.get("value"):
        isa_value = isa_short.get("value")
        isa_source = "short_text"
    elif isa_dropdown and isa_dropdown.get("value") is not None:
        val = isa_dropdown.get("value")
        options = ((isa_dropdown.get("type_config") or {}).get("options")) or []
        if isinstance(val, int):
            isa_source = "drop_down"
            match = _first(options, lambda o: o.get("orderindex") == val)
            if match:
                isa_value = match.get("name")
                isa_option_id = match.get("id")
                isa_option_index = match.get("orderindex")
        else:
            isa_source = "drop_down"
            match = _first(options, lambda o: o.get("id") == val)
            if match:
                isa_value = match.get("name")
                isa_option_id = match.get("id")
                isa_option_index = match.get("orderindex")
    elif isa_labels and isinstance(isa_labels.get("value"), list) and isa_labels.get("value"):
        # per requirement: return options.id as value (we'll keep also a resolved label if possible)
        isa_source = "labels"
        selected_ids = isa_labels.get("value")
        options = ((isa_labels.get("type_config") or {}).get("options")) or []
        # Choose the first id if multiple
        first_id = selected_ids[0]
        isa_option_id = first_id
        opt = _first(options, lambda o: o.get("id") == first_id)
        isa_value = (opt.get("label") if opt else None) or first_id

    # Extras (nice to have)
    status_name = (task.get("status") or {}).get("status")
    due_ts = ms_to_utc_iso(task.get("due_date"))
    list_id = (task.get("list") or {}).get("id")
    team_id = task.get("team_id")
    task_url = task.get("url")
    task_name = task.get("name")

    return {
        "task_id": task.get("id"),
        "team_id": team_id,
        "list_id": list_id,
        "task_name": task_name,
        "status": status_name,
        "task_url": task_url,
        "date_created": date_created_iso,
        "due_date": due_ts,

        "appointment_type_index": appointment_type_index,
        "appointment_type_name": appointment_type_name,
        "appointment_type_id": appointment_type_id,

        "isa": isa_value,
        "isa_source": isa_source,
        "isa_option_id": isa_option_id,
        "isa_option_index": isa_option_index,
    }

def insert_to_bigquery(row: Dict[str, Any]) -> None:
    client = bigquery.Client(project=PROJECT_ID)
    table_id = f"{PROJECT_ID}.{BQ_DATASET}.{BQ_TABLE}"
    # Use insertId for idempotency on retries
    errors = client.insert_rows_json(
        table=table_id,
        json_rows=[row],
        row_ids=[row.get("task_id") or None],
        skip_invalid_rows=False,
        ignore_unknown_values=True,
    )
    if errors:
        raise RuntimeError(f"BigQuery insert errors: {errors}")

def clickup_webhook(request: Request):
    """
    Cloud Function (HTTP) entrypoint.

    Expects a ClickUp webhook event body with keys: event, task_id, team_id, history_items...
    We read task_id, fetch the task from ClickUp, extract fields, and write a row to BigQuery.
    """
    try:
        if request.method != "POST":
            return make_response(("Only POST is allowed", 405))

        body = request.get_json(silent=True) or {}
        task_id = body.get("task_id")
        if not task_id:
            return make_response(("Missing task_id", 400))

        task = get_clickup_task(task_id)
        row = extract_fields(task)
        insert_to_bigquery(row)

        return make_response((json.dumps({"ok": True, "row": row}), 200, {"Content-Type": "application/json"}))
    except requests.HTTPError as http_err:
        status = http_err.response.status_code if http_err.response is not None else 500
        return make_response((json.dumps({"ok": False, "error": str(http_err)}), status, {"Content-Type": "application/json"}))
    except Exception as e:
        return make_response((json.dumps({"ok": False, "error": str(e)}), 500, {"Content-Type": "application/json"}))
