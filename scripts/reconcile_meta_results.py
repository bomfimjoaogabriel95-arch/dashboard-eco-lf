#!/usr/bin/env python3
"""Reconcile dashboard lead counts with the result event configured per Meta ad set."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


API_VERSION = "v27.0"
try:
    TIMEZONE = ZoneInfo("America/Sao_Paulo")
except ZoneInfoNotFoundError:
    # The Meta accounts report UTC-03:00. Brazil no longer observes DST.
    TIMEZONE = timezone(timedelta(hours=-3), "America/Sao_Paulo")
ACCOUNTS = {
    "eco": "act_1915790975429781",
    "lf": "act_207142644720381",
}
QUALITY_LEAD_ACTION = "offsite_lead_add_20_s_calls"
FORM_LEAD_ACTION = "onsite_conversion.lead_grouped"


def graph_get(token: str, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    query = dict(params or {})
    query["limit"] = 500
    url = f"https://graph.facebook.com/{API_VERSION}/{path}?{urlencode(query)}"
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    rows: list[dict[str, Any]] = []

    while url:
        request = Request(url, headers=headers)
        try:
            with urlopen(request, timeout=60) as response:
                payload = json.load(response)
        except HTTPError as exc:
            # Do not print request URLs or headers; the token must stay private.
            try:
                detail = json.load(exc)
                error = detail.get("error", {})
                message = error.get("error_user_msg") or error.get("error_user_title") or error.get("message", "Meta API request failed")
            except Exception:
                message = "Meta API request failed"
            raise RuntimeError(f"Meta API error {exc.code}: {message}") from None
        except (URLError, TimeoutError) as exc:
            raise RuntimeError(f"Could not reach Meta API: {type(exc).__name__}") from None

        if isinstance(payload.get("data"), list):
            rows.extend(payload["data"])
        else:
            return payload

        next_url = payload.get("paging", {}).get("next")
        if not next_url:
            url = ""
            continue
        parts = urlsplit(next_url)
        safe_query = [(key, value) for key, value in parse_qsl(parts.query) if key != "access_token"]
        url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(safe_query), parts.fragment))

    return {"data": rows}


def selected_result_action(adset: dict[str, Any]) -> str | None:
    """Select exactly one action using ad-set configuration, never campaign names."""
    goal = adset.get("optimization_goal")
    promoted = adset.get("promoted_object") or {}
    destination = adset.get("destination_type")

    if goal == "LEAD_GENERATION" and promoted.get("page_id"):
        return FORM_LEAD_ACTION
    if goal == "QUALITY_LEAD" and promoted.get("page_id"):
        return QUALITY_LEAD_ACTION
    if (
        goal == "OFFSITE_CONVERSIONS"
        and promoted.get("pixel_id")
        and promoted.get("custom_event_type") == "LEAD"
    ):
        return QUALITY_LEAD_ACTION

    # Non-lead objectives, including follower boosts, are deliberately excluded.
    if goal in {"LEAD_GENERATION", "QUALITY_LEAD", "OFFSITE_CONVERSIONS"} and destination == "ON_AD":
        raise RuntimeError(
            "A lead objective has no recognized result configuration: "
            f"ad set {adset.get('id')} goal={goal}"
        )
    return None


def get_adsets(token: str, account_id: str) -> dict[str, dict[str, Any]]:
    payload = graph_get(
        token,
        f"{account_id}/adsets",
        {
            "fields": "id,name,campaign_id,optimization_goal,promoted_object,destination_type,attribution_spec",
        },
    )
    result: dict[str, dict[str, Any]] = {}
    for row in payload["data"]:
        action = selected_result_action(row)
        if action:
            result[str(row["id"])] = {**row, "result_action_type": action}
    return result


def get_daily_results(
    token: str, account_id: str, adsets: dict[str, dict[str, Any]], first_day: date, last_day: date
) -> tuple[dict[tuple[str, date], int], dict[tuple[str, date], str]]:
    payload = graph_get(
        token,
        f"{account_id}/insights",
        {
            "level": "adset",
            "time_increment": "1",
            "time_range": json.dumps({"since": first_day.isoformat(), "until": last_day.isoformat()}),
            "action_breakdowns": "action_type",
            "action_report_time": "impression",
            "use_unified_attribution_setting": "true",
            "fields": "date_start,campaign_id,campaign_name,adset_id,adset_name,actions",
        },
    )

    daily: dict[tuple[str, date], int] = defaultdict(int)
    campaign_names: dict[tuple[str, date], str] = {}
    for row in payload["data"]:
        adset_id = str(row.get("adset_id", ""))
        config = adsets.get(adset_id)
        if not config:
            continue
        event_type = config["result_action_type"]
        amount = sum(
            int(round(float(action.get("value", 0))))
            for action in row.get("actions", [])
            if action.get("action_type") == event_type
        )
        day = date.fromisoformat(row["date_start"])
        campaign_id = str(row["campaign_id"])
        daily[(campaign_id, day)] += amount
        campaign_names[(campaign_id, day)] = row.get("campaign_name", "")
    return daily, campaign_names


def period_days(period: str, today: date, first_day: date) -> set[date]:
    if period == "month":
        start, end = first_day, today
    elif period == "today":
        start = end = today
    elif period == "yesterday":
        start = end = today - timedelta(days=1)
    else:  # dashboard last7d is the seven complete days before today
        start, end = max(first_day, today - timedelta(days=7)), today - timedelta(days=1)
    if end < start:
        return set()
    return {start + timedelta(days=i) for i in range((end - start).days + 1)}


def campaign_period_totals(
    account_key: str,
    campaigns: list[dict[str, Any]],
    account_adsets: dict[str, dict[str, Any]],
    daily: dict[tuple[str, date], int],
    dates: set[date],
) -> dict[str, int]:
    # Insights supplies the campaign ID; campaign JSON in the dashboard currently stores names.
    # Resolve names from the ad-set list to keep this mapping independent of campaign labels.
    names_by_campaign: dict[str, str] = {}
    for adset in account_adsets.values():
        # The caller adds the campaign name from Insights below when available.
        name = adset.get("campaign_name")
        if name:
            names_by_campaign[str(adset.get("campaign_id", ""))] = str(name)

    totals: dict[str, int] = defaultdict(int)
    for campaign in campaigns:
        if campaign.get("account") != account_key:
            continue
        if not campaign.get("leadsObj"):
            campaign["leads"] = 0
            continue
        name = str(campaign.get("name", ""))
        matching_ids = {
            campaign_id
            for campaign_id, campaign_name in names_by_campaign.items()
            if campaign_name == name
        }
        total = sum(value for (campaign_id, day), value in daily.items() if campaign_id in matching_ids and day in dates)
        campaign["leads"] = total
        if len(matching_ids) == 1:
            campaign["campaign_id"] = next(iter(matching_ids))
        totals[name] += total
    return dict(totals)


def update_data(path: Path, token: str, dry_run: bool) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    today = datetime.now(TIMEZONE).date()
    first_day = today.replace(day=1)
    daily_by_account: dict[str, dict[tuple[str, date], int]] = {}
    adsets_by_account: dict[str, dict[str, dict[str, Any]]] = {}
    campaign_names: dict[str, str] = {}

    for account_key, account_id in ACCOUNTS.items():
        adsets = get_adsets(token, account_id)
        for adset in adsets.values():
            adset["campaign_name"] = ""
        daily, names = get_daily_results(token, account_id, adsets, first_day, today)
        for (campaign_id, _day), campaign_name in names.items():
            campaign_names[campaign_id] = campaign_name
        for adset in adsets.values():
            adset["campaign_name"] = campaign_names.get(str(adset.get("campaign_id", "")), "")
        daily_by_account[account_key] = daily
        adsets_by_account[account_key] = adsets

    # The API result names are authoritative; keep a campaign ID on each ad set for mapping.
    # Campaign names are also used as a fallback for the existing dashboard campaign arrays.
    day_count = (today - first_day).days + 1
    result_by_account_day: dict[str, dict[int, int]] = {
        "eco": defaultdict(int),
        "lf": defaultdict(int),
    }
    result_by_account_campaign: dict[str, dict[str, int]] = {"eco": defaultdict(int), "lf": defaultdict(int)}
    result_by_account_campaign_day: dict[str, dict[str, dict[str, int]]] = {
        "eco": defaultdict(lambda: defaultdict(int)),
        "lf": defaultdict(lambda: defaultdict(int)),
    }

    for account_key, account_id in ACCOUNTS.items():
        daily = daily_by_account[account_key]
        for (campaign_id, day), value in daily.items():
            if first_day <= day <= today:
                result_by_account_day[account_key][day.day] += value
                campaign_name = campaign_names.get(campaign_id, "")
                result_by_account_campaign[account_key][campaign_name] += value
                result_by_account_campaign_day[account_key][campaign_name][day.isoformat()] += value

    for key, account_id in ACCOUNTS.items():
        daily = daily_by_account[key]
        for rows_name in ("eco_daily" if key == "eco" else "lf_daily",):
            for row in data.get(rows_name, []):
                day_num = int(row[0])
                row[2] = result_by_account_day[key].get(day_num, 0) if day_num <= today.day else 0
        data[f"leads_{key}"] = sum(result_by_account_day[key].values())
        if key in data.get("conta_mes", {}):
            data["conta_mes"][key]["leads"] = data[f"leads_{key}"]

        period_lists = data.get("campanhas", {})
        for period in ("month", "today", "yesterday", "last7d"):
            dates = period_days(period, today, first_day)
            account_campaigns = period_lists.get(period, [])
            campaign_period_totals(key, account_campaigns, adsets_by_account[key], daily, dates)

    for day_row in data.get("dias", []):
        day_num = int(day_row["dia"])
        day_row["leads_eco"] = result_by_account_day["eco"].get(day_num, 0) if day_num <= today.day else 0
        day_row["leads_lf"] = result_by_account_day["lf"].get(day_num, 0) if day_num <= today.day else 0

    data["lead_result_audit"] = {
        "period_start": first_day.isoformat(),
        "period_end": today.isoformat(),
        "timezone": "America/Sao_Paulo",
        "action_report_time": "impression",
        "attribution": "Meta unified ad-set attribution",
        "method": "one configured result action per ad set; no summing of lead aliases",
        "by_account": {key: data[f"leads_{key}"] for key in ACCOUNTS},
        "by_campaign": {
            key: {name: value for name, value in result_by_account_campaign[key].items() if name}
            for key in ACCOUNTS
        },
        "by_campaign_day": {
            key: {
                name: dict(sorted(days.items()))
                for name, days in result_by_account_campaign_day[key].items()
                if name
            }
            for key in ACCOUNTS
        },
        "adset_result_actions": {
            key: {
                adset_id: {
                    "campaign_id": config.get("campaign_id"),
                    "adset_name": config.get("name"),
                    "optimization_goal": config.get("optimization_goal"),
                    "destination_type": config.get("destination_type"),
                    "promoted_object": config.get("promoted_object"),
                    "attribution_spec": config.get("attribution_spec"),
                    "result_action_type": config.get("result_action_type"),
                }
                for adset_id, config in sorted(adsets_by_account[key].items())
            }
            for key in ACCOUNTS
        },
        "updated_at": datetime.now(TIMEZONE).isoformat(timespec="seconds"),
    }
    data["atualizado_em"] = datetime.now(TIMEZONE).isoformat(timespec="microseconds")

    if not dry_run:
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return data["lead_result_audit"]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("data", type=Path, nargs="?", default=Path("data.json"))
    parser.add_argument("--dry-run", action="store_true", help="Query Meta and print totals without writing data.json")
    args = parser.parse_args()
    token = os.environ.get("META_ADS_TOKEN", "").strip()
    if not token:
        print("META_ADS_TOKEN is not set", file=sys.stderr)
        return 2
    try:
        audit = update_data(args.data, token, args.dry_run)
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        print(f"Reconciliation failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(audit, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
