"""Matching and classification.

Pure function: (website locations, CRM accounts, CRM contacts) -> list of cases.
No network, no database, no clock, so the same inputs always give the same
proposals. That is what makes daily re-runs safe and the logic unit-testable.

A case is one reviewable card: either a website location or a CRM account under
the operator that the website no longer lists. Each case carries the evidence a
reviewer needs and an ordered list of CRM writes ("actions") that run only after
approval. A case with no actions is a clean match.
"""
from difflib import SequenceMatcher

from . import config
from .normalize import (house_number, is_po_box, name_similarity, person_key,
                        phone_key, street_key, zip5)

PARENT_SUFFIX = " (Parent Account)"


# ---------------------------------------------------------------- the SOP ----
def is_billing_locked(account):
    """Billing SOP: revenue history AND outstanding AR > 0 means billing needs the
    account preserved, so its parent must NOT change. Both conditions required."""
    return (account.get("lifetime_revenue") or 0) > 0 and (account.get("outstanding_ar") or 0) > 0


# ------------------------------------------------------------ comparisons ----
def _site(obj):
    """Address view of either a website location or a CRM account."""
    if "billing_street" in obj:
        return obj["billing_street"], obj["billing_city"], obj["billing_state"], obj["billing_zip"]
    return obj["street"], obj["city"], obj["state"], obj["zip"]


def same_address(a, b):
    """Same building. The house number is a hard gate: similar street text with a
    different number is a different facility."""
    (a_street, a_city, a_state, a_zip), (b_street, b_city, b_state, b_zip) = _site(a), _site(b)
    if (a_state or "").upper() != (b_state or "").upper():
        return False
    if not house_number(a_street) or house_number(a_street) != house_number(b_street):
        return False
    key_a, key_b = street_key(a_street), street_key(b_street)
    if key_a != key_b and SequenceMatcher(None, key_a, key_b).ratio() < config.STREET_FUZZ:
        return False
    same_city = (a_city or "").strip().lower() == (b_city or "").strip().lower()
    return same_city or (zip5(a_zip) != "" and zip5(a_zip) == zip5(b_zip))


def compare(location, account, contacts_by_account, target_parent_id):
    _, city, state, zip_code = _site(account)
    contacts = contacts_by_account.get(account["account_id"], [])
    signals = {
        "address": same_address(location, account),
        "same_state": state.upper() == location["state"].upper(),
        "same_city": city.strip().lower() == location["city"].strip().lower(),
        "same_zip": zip5(zip_code) == zip5(location["zip"]),
        "po_box": is_po_box(account["billing_street"]) or not account["billing_street"].strip(),
        "name_sim": round(name_similarity(location["name"], account["name"]), 2),
        "phone": phone_key(location["phone"]) != "" and phone_key(location["phone"]) == phone_key(account["phone"]),
        "admin": location["administrator"] != "" and person_key(location["administrator"]) in
                 {person_key(c["name"]) for c in contacts if c.get("is_active", True)},
        "parent_ok": account["parent_id"] == target_parent_id,
    }
    # Tier A: same building. Tier B: the CRM has no usable street (PO Box), so the
    # name must agree AND a second independent signal (phone or administrator).
    signals["candidate"] = signals["address"] or (
        signals["same_state"] and signals["same_city"] and signals["po_box"]
        and signals["name_sim"] >= config.NAME_SAME and (signals["phone"] or signals["admin"]))
    return signals


# ----------------------------------------------------------------- helpers ----
def parent_label(account):
    return (account.get("parent_name") or "").replace(PARENT_SUFFIX, "") or "no parent"


def _snapshot(account, contacts_by_account):
    keys = ("account_id", "name", "parent_id", "billing_street", "billing_city", "billing_state",
            "billing_zip", "care_type", "status", "phone", "lifetime_revenue", "outstanding_ar", "note")
    snap = {k: account.get(k) for k in keys}
    snap["parent"] = parent_label(account)
    snap["contacts"] = [f"{c['name']} ({c['title']})" for c in contacts_by_account.get(account["account_id"], [])]
    return snap


def _update(account, fields):
    return {"op": "update", "account_id": account["account_id"], "account_name": account["name"],
            "fields": fields, "before": {k: account.get(k, "") for k in fields}}


def _with_note(account, text):
    existing = (account.get("note") or "").strip()
    return f"{existing} | {text}" if existing else text


def _care_types(location):
    return [config.CARE_MAP[o] for o in location["care_offerings"] if o in config.CARE_MAP]


def _site_fields(location, parent_id, note):
    care = _care_types(location)
    return {"name": location["name"], "parent_id": parent_id, "billing_street": location["street"],
            "billing_city": location["city"], "billing_state": location["state"], "billing_zip": location["zip"],
            "care_type": care[0] if care else "", "phone": location["phone"], "status": "Active", "note": note}


def _money(value):
    return f"${value or 0:,.0f}"


def _list(items):
    items = list(items)
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def _core_rank(account, signals):
    """What makes one copy the record to keep. Order matters, most decisive first."""
    return (signals["parent_ok"], signals["phone"], signals["admin"],
            signals["name_sim"] >= config.NAME_SAME, (account.get("lifetime_revenue") or 0) > 0)


# ---------------------------------------------------------- location cases ----
def _plan_location(location, candidates, near_misses, ctx, forced_id=None):
    target_id, target_name, today, contacts = ctx["target_id"], config.TARGET_PARENT_NAME, ctx["today"], ctx["contacts"]
    case = {"case_key": f"loc:{location['slug']}", "title": location["name"],
            "subtitle": f"{location['city']}, {location['state']}", "tags": [], "reasons": [], "actions": [],
            "evidence": {"site": location, "accounts": [], "near_misses": near_misses}}
    reasons, tags, actions = case["reasons"], case["tags"], case["actions"]
    if "directory" not in location.get("found_on", ["directory"]):
        reasons.append(f"Website: not in the paginated directory, linked only from {', '.join(location['found_on'])}.")

    # ---- no CRM account for this building: create one
    if not candidates:
        note = f"Created by ownership sync {today}: listed on the {target_name} website, no existing CRM account at this address."
        actions.append({"op": "create", "ref": "new", "fields": _site_fields(location, target_id, note)})
        tags.append("new_account")
        reasons.append("No CRM account under any parent is at this address.")
        for miss in near_misses:
            reasons.append(f"Considered and rejected: {miss['account']['name']} ({miss['account']['parent']}), {miss['why']}.")
        case["confidence"] = "medium" if near_misses else "high"
        case["summary"] = f"Create a new account under {target_name}."
        proof = f"No CRM account under any company is at {location['street']}, {location['city']}."
        if near_misses:
            miss = near_misses[0]
            proof += (f" '{miss['account']['name']}' ({miss['account']['parent']}) looks similar but is a different "
                      f"facility: {miss['why']}.")
        case["evidence"]["brief"] = {
            "today": f"The {target_name} website lists this community, but the CRM has no account for it.", "proof": proof}
        return case

    # ---- pick the record to keep
    def soft_rank(item):
        account, signals = item
        return (_core_rank(account, signals), config.PREDECESSOR_YEAR.get(parent_label(account), 0),
                len(contacts.get(account["account_id"], [])))
    ranked = sorted(sorted(candidates, key=lambda item: item[0]["account_id"]), key=soft_rank, reverse=True)
    ambiguous = len(ranked) > 1 and _core_rank(*ranked[0]) == _core_rank(*ranked[1])
    if forced_id:
        ranked.sort(key=lambda item: item[0]["account_id"] != forced_id)
    survivor, sig = ranked[0]
    current_ref = survivor["account_id"]  # id of the facility's live account after the plan runs
    summary = []
    # Plain-language lines for the top of the card: what is wrong today, and the facts that prove the fix.
    today_lines, proof_lines = [], []
    same = [label for label, hit in (("street address", sig["address"]), ("phone number", sig["phone"]),
            (f"administrator ({location['administrator']})", sig["admin"])) if hit]
    if sig["address"]:
        proof_lines.append(f"Same {_list(same)} as the CRM account '{survivor['name']}'.")
    else:
        proof_lines.append(f"Same name, {_list(same)} as the CRM account. The CRM street is a billing PO Box, which is left as is.")

    matched_on = [label for label, hit in (("street address", sig["address"]), ("phone", sig["phone"]),
                  ("administrator is a CRM contact", sig["admin"]), ("name", sig["name_sim"] >= config.NAME_SAME),
                  (f"already under {target_name}", sig["parent_ok"])) if hit]
    reasons.append(f"Matched to {survivor['name']} on: {', '.join(matched_on)}.")
    if not sig["address"] and sig["po_box"]:
        reasons.append(f"CRM street is '{survivor['billing_street']}' (a billing PO Box), so the match rests on name plus "
                       "a second signal. The PO Box is a valid billing address and is left as is.")
    if ambiguous:
        tied = [a["name"] for a, s in ranked if _core_rank(a, s) == _core_rank(survivor, sig) or a is survivor]
        hint = parent_label(survivor)
        reasons.append(
            f"LOW CONFIDENCE: {len(tied)} accounts at this address are equally plausible ({'; '.join(tied)}). "
            + ("Reviewer chose which record to keep." if forced_id else
               (f"No data separates them. Tie-break only: the {hint} record is kept because the website's About page names "
                f"{hint} as the most recent group to join ({config.PREDECESSOR_YEAR[hint]}). The page does not say this "
                "facility was one of them. "
                if hint in config.PREDECESSOR_YEAR else "No data separates them. Kept record chosen by a stable tie-break. ")
               + "Pick a different record to keep before approving if you know better."))
        case["evidence"]["survivor_options"] = [a["account_id"] for a, _ in ranked]
        today_lines.append(f"The CRM has {len(ranked)} old accounts for this one building ({_list(a['name'] for a, _ in ranked)}), "
                           f"and none is under {target_name}.")
        proof_lines[:] = [f"All {len(ranked)} are at {location['street']}. Nothing in the data says which one is best to keep, "
                          "so the pick is a tie-break. Check it before approving."]

    update = {}
    wrong_parent = survivor["parent_id"] != target_id
    if wrong_parent and is_billing_locked(survivor):
        # SOP: preserve the old account untouched, create a new one, link old -> new.
        note = (f"Created by ownership sync {today} (CHOW). Prior account {survivor['account_id']} "
                f"'{survivor['name']}' under {parent_label(survivor)} is preserved for billing.")
        actions.append({"op": "create", "ref": "new", "fields": _site_fields(location, target_id, note)})
        actions.append(_update(survivor, {"chow_current_account": "$new"}))
        current_ref = "$new"
        tags.append("chow")
        case["evidence"]["sop"] = (
            f"Billing SOP applies: lifetime revenue {_money(survivor['lifetime_revenue'])} and outstanding AR "
            f"{_money(survivor['outstanding_ar'])}. The existing account stays exactly as it is under "
            f"{parent_label(survivor)}; a new account is created under {target_name} and the old account's "
            "chow_current_account points to it.")
        reasons.append(case["evidence"]["sop"])
        summary.append(f"CHOW: keep {survivor['name']} untouched under {parent_label(survivor)}, create a new account "
                       f"under {target_name}, link old to new")
        today_lines.append(f"The CRM has this facility under {parent_label(survivor)}, but {target_name} lists it on its website.")
        proof_lines.append(f"It has {_money(survivor['lifetime_revenue'])} in lifetime revenue and "
                           f"{_money(survivor['outstanding_ar'])} in open AR, so the billing SOP says the old account stays "
                           f"untouched. A new {target_name} account is created and the old one is linked to it.")
    else:
        if wrong_parent:
            update["parent_id"] = target_id
            tags.append("reparent")
            reasons.append(
                f"Parent is {parent_label(survivor)} but the facility is on the {target_name} website. SOP check: lifetime "
                f"revenue {_money(survivor['lifetime_revenue'])}, outstanding AR {_money(survivor['outstanding_ar'])}, "
                "so it is not billing-locked and is re-parented directly.")
            summary.append(f"move from {parent_label(survivor)} to {target_name}")
            if not ambiguous:
                where = "with no parent company" if not survivor["parent_id"] else f"under {parent_label(survivor)}"
                today_lines.append(f"The CRM has this facility {where}, but {target_name} lists it on its website.")
            proof_lines.append(f"Open AR is {_money(survivor['outstanding_ar'])}, so the billing SOP allows moving the "
                               "existing account directly.")
        if survivor["name"] != location["name"]:
            update["name"] = location["name"]
            cosmetic = sig["name_sim"] >= config.NAME_SAME
            tags.append("rename_cosmetic" if cosmetic else "rename")
            reasons.append(f"CRM name '{survivor['name']}' differs from the website's '{location['name']}' ("
                           + ("same words, different spelling" if cosmetic else "outdated name") + ").")
            summary.append(f"rename '{survivor['name']}' to '{location['name']}'")
            if not ambiguous:
                today_lines.append((f"The CRM spells the name '{survivor['name']}'. The website spells it '{location['name']}'."
                                    if cosmetic else
                                    f"The CRM still uses an old name, '{survivor['name']}'. The website calls it '{location['name']}'."))
        if sig["address"] and not sig["same_zip"]:
            update["billing_zip"] = location["zip"]
            tags.append("fix_zip")
            reasons.append(f"Zip {survivor['billing_zip']} differs from the website's {location['zip']}; street and city agree.")
            summary.append(f"fix zip to {location['zip']}")
            today_lines.append(f"The CRM has zip code {survivor['billing_zip']}. The website has {location['zip']}.")
            proof_lines.append("Street and city match, so the zip is a typo.")
        if sig["address"] and not sig["same_city"]:
            update["billing_city"] = location["city"]
            tags.append("fix_city")
            summary.append(f"fix city to {location['city']}")
        if config.REPLACE_PO_BOX and not sig["address"] and sig["po_box"]:
            update["billing_street"] = location["street"]
            tags.append("fix_street")
            summary.append("replace PO Box with street address")
        care = _care_types(location)
        if care and survivor["care_type"] not in care:
            update["care_type"] = care[0]
            tags.append("fix_care_type")
            reasons.append(f"Care type '{survivor['care_type']}' is not among the website's offerings ({', '.join(location['care_offerings'])}).")
            summary.append(f"care type to {care[0]}")
            today_lines.append(f"The CRM care type is '{survivor['care_type']}'. The website offers {_list(location['care_offerings'])}.")
        if survivor["status"] != "Active":
            update["status"] = "Active"
            tags.append("reactivate")
            reasons.append(f"Status is {survivor['status']} but the community is live on the website.")
            summary.append("set Active")
            today_lines.append(f"The CRM marks it {survivor['status']}, but it is live on the website.")
        if "parent_id" in update or "name" in update:
            changes = []
            if "name" in update:  # every rename, cosmetic or not, keeps the old spelling searchable
                changes.append(f"renamed from '{survivor['name']}'")
            if "parent_id" in update:
                changes.append(f"moved from {parent_label(survivor)} to {target_name}")
            update["note"] = _with_note(survivor, f"Ownership sync {today}: {' and '.join(changes)} per operator website.")
        if update:
            actions.append(_update(survivor, update))

    case["evidence"]["accounts"].append({"role": "prior owner record" if "chow" in tags else "keep",
                                         "account": _snapshot(survivor, contacts), "signals": sig})

    # ---- the other accounts at the same building
    duplicates = 0
    for other, other_sig in ranked[1:]:
        if is_billing_locked(other):
            actions.append(_update(other, {"chow_current_account": current_ref}))
            tags.append("chow_link")
            role = "prior owner record"
            reasons.append(f"{other['name']} ({parent_label(other)}) has revenue and open AR, so it is preserved and "
                           "linked to the current account instead of being marked a duplicate.")
            summary.append(f"CHOW-link {other['name']} to the current account")
        else:
            note = _with_note(other, f"Ownership sync {today}: stale copy of the facility now listed as "
                                     f"'{location['name']}' at the same address. See duplicate_of_account.")
            actions.append(_update(other, {"status": "Inactive", "duplicate_of_account": current_ref, "note": note}))
            duplicates += 1
            role = "duplicate"
            reasons.append(f"{other['name']} ({parent_label(other)}) is at the same address: a stale copy of this facility.")
        case["evidence"]["accounts"].append({"role": role, "account": _snapshot(other, contacts), "signals": other_sig})
    if duplicates:
        tags.append("duplicate")
        summary.append(f"mark {duplicates} duplicate{'s' if duplicates > 1 else ''} Inactive")
        if not ambiguous:
            today_lines.append(f"The CRM has {len(ranked)} accounts for this one building.")
            edge = [text for text, hit in ((f"is already under {target_name}", sig["parent_ok"]),
                    ("has the website's phone number", sig["phone"]), ("lists the website's administrator", sig["admin"])) if hit]
            others = [a["name"] for a, _ in ranked[1:]]
            one = len(others) == 1
            who = (("The other record" if one else "The other records") + " with the same name"
                   if all(n == survivor["name"] for n in others) else _list(f"'{n}'" for n in others))
            proof_lines.append(f"'{survivor['name']}' is kept because it {_list(edge) if edge else 'ranks highest'}. "
                               f"{who} {'is' if one else 'are'} at the same address and {'is' if one else 'are'} retired as "
                               f"{'a duplicate' if one else 'duplicates'}.")

    corroboration = sum([sig["name_sim"] >= config.NAME_SAME, sig["phone"], sig["admin"], sig["parent_ok"]])
    if ambiguous:
        case["confidence"] = "low"
    elif sig["address"]:
        case["confidence"] = "high" if corroboration >= 1 else "medium"
    else:
        case["confidence"] = "high" if sig["phone"] and sig["admin"] else "medium"
    if not actions:
        tags.append("match")
    text = "; ".join(summary) if summary else f"Confident match to {survivor['name']}. No change needed."
    case["summary"] = text[0].upper() + text[1:] + ("" if text.endswith(".") else ".")
    case["evidence"]["brief"] = {"today": " ".join(today_lines) or "The CRM already matches the website.",
                                 "proof": " ".join(proof_lines)}
    return case


# ---------------------------------------------- accounts the site dropped ----
def _plan_off_site(account, facilities, resolved, ctx):
    target_id, target_name, today, contacts = ctx["target_id"], config.TARGET_PARENT_NAME, ctx["today"], ctx["contacts"]
    successors = [o for o in facilities if o["account_id"] != account["account_id"] and o["account_id"] not in resolved
                  and o["parent_id"] not in ("", target_id) and o["status"] == "Active" and same_address(account, o)]
    case = {"case_key": f"acct:{account['account_id']}", "title": account["name"],
            "subtitle": f"{account['billing_city']}, {account['billing_state']}", "tags": ["off_site"],
            "reasons": [f"Under {target_name} in the CRM, but no community on the website matches this account."],
            "actions": [], "evidence": {"site": None, "near_misses": [],
            "accounts": [{"role": "not on website", "account": _snapshot(account, contacts), "signals": {}}]}}
    for successor in successors:
        case["evidence"]["accounts"].append({"role": "current owner record", "account": _snapshot(successor, contacts),
                                             "signals": {"address": True}})
    if successors:
        successor = successors[0]
        case["reasons"].append(f"An active account at the same address exists under {parent_label(successor)} "
                               f"({successor['name']}), which points to a sale.")
        if is_billing_locked(account):
            case["actions"].append(_update(account, {"chow_current_account": successor["account_id"]}))
            case["tags"].append("chow_link")
            case["evidence"]["sop"] = (
                f"Billing SOP applies: lifetime revenue {_money(account['lifetime_revenue'])} and outstanding AR "
                f"{_money(account['outstanding_ar'])}. The parent is not changed and the account is left as is. The new "
                f"owner's account already exists, so no account is created; chow_current_account points to it.")
            case["reasons"].append(case["evidence"]["sop"])
            case["summary"] = f"CHOW-link to {successor['name']} ({parent_label(successor)}). Old account preserved for billing."
            proof = (f"It has {_money(account['lifetime_revenue'])} in lifetime revenue and {_money(account['outstanding_ar'])} in "
                     "open AR, so the billing SOP says this account stays untouched. It is linked to the new owner's existing "
                     "account, and no new account is created.")
        else:
            note = _with_note(account, f"Ownership sync {today}: no longer on the {target_name} website; the facility's "
                                       f"current account is under {parent_label(successor)}. See duplicate_of_account.")
            case["actions"].append(_update(account, {"status": "Inactive", "duplicate_of_account": successor["account_id"], "note": note}))
            case["tags"].append("duplicate")
            case["reasons"].append("No revenue with open AR, so the stale copy is retired in favor of the current owner's account.")
            case["summary"] = f"Mark Inactive as a duplicate of {successor['name']} ({parent_label(successor)})."
            proof = "It has no open AR, so the stale copy is retired in favor of the new owner's account."
        case["confidence"] = "high" if len(successors) == 1 else "low"
        case["evidence"]["brief"] = {
            "today": (f"The CRM has this facility under {target_name}, but the {target_name} website no longer lists it. "
                      f"{parent_label(successor)} has an account at the same address ('{successor['name']}'), which points to a sale."),
            "proof": proof}
    else:
        note = _with_note(account, f"Ownership sync {today}: not listed on the {target_name} website. Sold or closed is "
                                   "unknown, so confirm ownership before corporate outreach.")
        case["actions"].append(_update(account, {"status": "Needs Review", "note": note}))
        case["tags"].append("needs_review")
        case["reasons"].append("No account at the same address under another parent, so the new owner is unknown. "
                               "The parent link is kept and the account is flagged for a person to confirm.")
        case["summary"] = "Set status to Needs Review with a note. Parent unchanged until the new owner is known."
        case["confidence"] = "medium"
        case["evidence"]["brief"] = {
            "today": f"The CRM has this facility under {target_name}, but the {target_name} website no longer lists it.",
            "proof": ("No other company has an account at this address in the CRM, so whether it was sold or closed is "
                      "unknown. It is flagged for a person to confirm, and nothing else changes.")}
    return case


# ------------------------------------------------------------------- entry ----
def find_target_parent(accounts):
    for account in accounts:
        if not account["parent_id"] and account["name"].replace(PARENT_SUFFIX, "").strip() == config.TARGET_PARENT_NAME:
            return account
    raise LookupError(f"no parent account named '{config.TARGET_PARENT_NAME}' in the CRM")


def build_cases(locations, accounts, contacts, today, forced=None):
    """forced: {location slug: account_id} when a reviewer overrides which record to keep."""
    forced = forced or {}
    target_id = find_target_parent(accounts)["account_id"]
    contacts_by_account = {}
    for contact in contacts:
        contacts_by_account.setdefault(contact["account_id"], []).append(contact)
    parent_ids = {a["parent_id"] for a in accounts if a["parent_id"]}
    facilities = [a for a in accounts if a["account_id"] not in parent_ids and not a["name"].endswith(PARENT_SUFFIX)]
    # Already handled by an earlier approved decision: never matched or proposed again.
    resolved = {a["account_id"] for a in facilities if a.get("duplicate_of_account") or a.get("chow_current_account")}
    ctx = {"target_id": target_id, "today": today, "contacts": contacts_by_account}

    cases, claimed = [], set()
    for location in locations:
        candidates, near_misses = [], []
        for account in facilities:
            if account["account_id"] in resolved:
                continue
            signals = compare(location, account, contacts_by_account, target_id)
            if signals["candidate"]:
                candidates.append((account, signals))
            elif signals["phone"] or signals["name_sim"] >= config.NAME_NEAR_MISS or (
                    signals["same_state"] and signals["same_city"] and signals["name_sim"] >= 0.2):
                why = (f"different state ({account['billing_state']} vs {location['state']})" if not signals["same_state"]
                       else f"different city ({account['billing_city']} vs {location['city']})" if not signals["same_city"]
                       else f"different street address ({account['billing_street']} vs {location['street']})")
                near_misses.append({"account": _snapshot(account, contacts_by_account), "signals": signals, "why": why})
        near_misses = sorted(near_misses, key=lambda m: -m["signals"]["name_sim"])[:3]
        claimed.update(account["account_id"] for account, _ in candidates)
        cases.append(_plan_location(location, candidates, near_misses, ctx, forced.get(location["slug"])))

    for account in sorted(facilities, key=lambda a: a["name"]):
        if (account["parent_id"] == target_id and account["status"] == "Active"
                and account["account_id"] not in claimed and account["account_id"] not in resolved):
            cases.append(_plan_off_site(account, facilities, resolved, ctx))
    return cases
