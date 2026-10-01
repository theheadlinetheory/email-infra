"""Poll SmartLead for Generic A and Q accounts, then tag + enable warmup.

Run: cd ~/THT/email-infra && python3 scripts/finalize_groups.py
Polls every 60s for up to 60 minutes. Once accounts appear, tags and enables warmup.
"""

import os
import sys
import json
import time
import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), '.env')) as f:
    for line in f:
        line = line.strip()
        if line and not line.startswith('#') and '=' in line:
            k, v = line.split('=', 1)
            os.environ[k.strip()] = v.strip()

from db import get_state, set_state

SMARTLEAD_API = 'https://server.smartlead.ai/api/v1'
SMARTLEAD_KEY = os.environ.get('SMARTLEAD_API_KEY', '')
SMARTLEAD_INTERNAL = 'https://server.smartlead.ai/api'
SMARTLEAD_JWT = os.environ.get('SMARTLEAD_JWT', '')
SMARTLEAD_GQL = os.environ.get('SMARTLEAD_GQL', 'https://fe-gql.smartlead.ai/v1/graphql')
ZAPMAIL_TAG_ID = 262254


def sl_headers():
    return {"Authorization": f"Bearer {SMARTLEAD_JWT}", "Content-Type": "application/json"}


def gql(query, variables=None):
    b = {"query": query}
    if variables:
        b["variables"] = variables
    r = requests.post(SMARTLEAD_GQL, headers=sl_headers(), json=b, timeout=30)
    return r.json()


def find_accounts(domain_set):
    found = []
    offset = 0
    for _ in range(30):
        url = f"{SMARTLEAD_API}/email-accounts/?api_key={SMARTLEAD_KEY}&offset={offset}&limit=100"
        r = requests.get(url, timeout=30)
        if r.status_code == 429:
            time.sleep(10)
            r = requests.get(url, timeout=30)
        if r.status_code != 200:
            break
        accts = r.json()
        if not isinstance(accts, list) or not accts:
            break
        for a in accts:
            email = a.get('from_email', a.get('email', ''))
            domain = email.split('@')[-1] if '@' in email else ''
            if domain in domain_set:
                found.append({'id': a['id'], 'email': email})
        if len(accts) < 100:
            break
        offset += 100
        time.sleep(0.5)
    return found


def get_or_create_tag(name, all_tags):
    if name in all_tags:
        return all_tags[name]['id']
    used_colors = {t.get('color', '').upper() for t in all_tags.values()}
    palette = ["#FF6B6B", "#FF8E72", "#FFA94D", "#FFD43B", "#A9E34B",
               "#51CF66", "#20C997", "#22B8CF", "#339AF0", "#5C7CFA",
               "#7950F2", "#BE4BDB", "#E64980", "#F06595", "#CC5DE8"]
    color = next((c for c in palette if c.upper() not in used_colors), "#7950F2")
    mut = """mutation($o: tags_insert_input!) { insert_tags_one(object: $o) { id name color } }"""
    result = gql(mut, {"o": {"name": name, "color": color}})
    tag = result.get('data', {}).get('insert_tags_one', {})
    if tag:
        all_tags[name] = tag
    return tag.get('id')


def finalize_group(letter, found_ids, tag_ids):
    print(f"\n  Tagging + warmup for Generic {letter} ({len(found_ids)} accounts)...")
    warmup_body = {"warmup_enabled": True, "total_warmup_per_day": 15,
                   "daily_rampup": 5, "reply_rate_percentage": 40}
    tagged = 0
    warmed = 0

    for i, acc_id in enumerate(found_ids):
        # Tag
        tag_body = {"id": acc_id, "tags": tag_ids, "clientId": None}
        r = requests.post(f"{SMARTLEAD_INTERNAL}/email-account/save-management-details",
                          headers=sl_headers(), json=tag_body, timeout=30)
        if r.status_code == 429:
            time.sleep(10)
            r = requests.post(f"{SMARTLEAD_INTERNAL}/email-account/save-management-details",
                              headers=sl_headers(), json=tag_body, timeout=30)
        if r.status_code == 200:
            tagged += 1

        # Warmup
        wr = requests.post(f"{SMARTLEAD_API}/email-accounts/{acc_id}/warmup?api_key={SMARTLEAD_KEY}",
                           json=warmup_body, timeout=30)
        if wr.status_code == 429:
            time.sleep(5)
            wr = requests.post(f"{SMARTLEAD_API}/email-accounts/{acc_id}/warmup?api_key={SMARTLEAD_KEY}",
                               json=warmup_body, timeout=30)
        if wr.status_code == 200:
            warmed += 1

        # Full warmup config
        wd = requests.get(f"{SMARTLEAD_INTERNAL}/email-account/fetch-warmup-details-by-email-account-id/{acc_id}",
                          headers=sl_headers(), timeout=30)
        warmup_key = ""
        if wd.status_code == 200:
            msg = wd.json().get("message") or {}
            warmup_key = msg.get("warmup_key_id", "") if isinstance(msg, dict) else ""
        if warmup_key:
            full_body = {
                "emailAccountId": str(acc_id), "maxEmailPerDay": 15,
                "isRampupEnabled": True, "rampupValue": 5,
                "warmupMinCount": 10, "warmupMaxCount": 15,
                "replyRate": 40, "dailyReplyLimit": 15,
                "autoAdjustWarmup": False, "sendWarmupsOnlyOnWeekdays": False,
                "useCustomDomain": False, "status": "ACTIVE", "warmupKeyId": warmup_key
            }
            requests.post(f"{SMARTLEAD_INTERNAL}/email-account/save-warmup",
                          headers=sl_headers(), json=full_body, timeout=30)

        # time_to_wait
        try:
            requests.post(f"{SMARTLEAD_API}/email-accounts/{acc_id}/settings?api_key={SMARTLEAD_KEY}",
                          json={"time_to_wait_in_mins": 5}, timeout=15)
        except Exception:
            pass

        if (i + 1) % 10 == 0:
            print(f"    {i + 1}/{len(found_ids)} done...")
        time.sleep(0.3)

    print(f"  Generic {letter}: tagged {tagged}/{len(found_ids)}, warmup {warmed}/{len(found_ids)}")
    return tagged, warmed


def main():
    groups = {}
    for letter in ['Q', 'A']:
        state = get_state(f'generic_group_wizard_{letter}')
        if not state:
            print(f"No wizard state for Generic {letter}, skipping")
            continue
        domains = {d['domain'] for d in state.get('domains', [])}
        groups[letter] = {'state': state, 'domains': domains, 'expected': len(domains) * 3}

    if not groups:
        print("No groups to finalize")
        return

    summary = ', '.join(f"Generic {l} ({g['expected']} expected)" for l, g in groups.items())
    print(f"Waiting for SmartLead accounts for: {summary}")
    print("Polling every 60s for up to 60 minutes...\n")

    completed = set()
    start = time.time()
    MAX_WAIT = 60 * 60

    # Get/create tags upfront
    tags_result = gql("{ tags { id name color } }")
    all_tags = {t["name"]: t for t in tags_result.get("data", {}).get("tags", [])}
    today_str = time.strftime("%-m/%-d/%y")
    date_tag_id = get_or_create_tag(today_str, all_tags)

    while len(completed) < len(groups) and (time.time() - start) < MAX_WAIT:
        for letter, g in groups.items():
            if letter in completed:
                continue

            found = find_accounts(g['domains'])
            elapsed = int(time.time() - start)
            print(f"[{elapsed}s] Generic {letter}: {len(found)}/{g['expected']} accounts in SmartLead")

            if len(found) >= g['expected']:
                group_tag_id = get_or_create_tag(f"Generic {letter}", all_tags)
                if not group_tag_id or not date_tag_id:
                    print(f"  ERROR: Failed to get tags for Generic {letter}")
                    continue

                tag_ids = [ZAPMAIL_TAG_ID, group_tag_id, date_tag_id]
                found_ids = [a['id'] for a in found]
                tagged, warmed = finalize_group(letter, found_ids, tag_ids)

                # Update wizard state
                state = g['state']
                state['phase'] = 'complete'
                state['accounts_found'] = len(found_ids)
                state['accounts_tagged'] = tagged
                state['accounts_warmed'] = warmed
                state['finalize_step'] = 'done'
                state['finalize_detail'] = f'{tagged} tagged, {warmed} warmup'
                set_state(f'generic_group_wizard_{letter}', state)
                print(f"  Generic {letter} COMPLETE!")
                completed.add(letter)

        if len(completed) < len(groups):
            time.sleep(60)

    if len(completed) < len(groups):
        remaining = set(groups.keys()) - completed
        print(f"\nTimed out waiting for: {', '.join(f'Generic {l}' for l in remaining)}")
    else:
        print(f"\nAll groups finalized successfully!")


if __name__ == '__main__':
    main()
