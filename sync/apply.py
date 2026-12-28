"""The only code path that writes to the CRM. It runs when a reviewer approves.

Before each write the live account is re-read:
  * if the fields no longer hold the values the proposal was built on, the
    proposal is stale and nothing more is written (the next run re-proposes)
  * the billing SOP is re-checked, so AR that appeared after the proposal was
    created still blocks a parent change
  * if the account already holds the proposed values, the step is skipped
Progress is saved after every step, so a retry resumes and never repeats a
create.
"""
from datetime import datetime, timezone

from . import config
from .crm import CRM, CRMError
from .matcher import build_cases, is_billing_locked, same_address
from .store import now


class StaleProposal(RuntimeError):
    pass


def _resolve(fields, refs):
    resolved = {k: refs.get(v, v) if isinstance(v, str) else v for k, v in fields.items()}
    pending = [k for k, v in resolved.items() if isinstance(v, str) and v.startswith("$")]
    if pending:
        raise StaleProposal(f"unresolved reference in {pending}")
    return resolved


def _replan_with_survivor(store, proposal, crm, survivor_id):
    """Reviewer picked a different record to keep: rebuild this one case from live data."""
    location = proposal["evidence"]["site"]
    today = datetime.now(timezone.utc).date().isoformat()
    cases = build_cases([location], crm.list_accounts(), crm.list_contacts(), today, forced={location["slug"]: survivor_id})
    case = cases[0]
    store.save_progress(proposal["id"], case["actions"], case["evidence"], case["summary"], case["reasons"])
    return store.get_proposal(proposal["id"])


def apply_proposal(store, proposal_id, note="", survivor_id=None, crm=None):
    proposal = store.get_proposal(proposal_id)
    if proposal is None or proposal["status"] not in ("pending", "failed"):
        raise ValueError("proposal is not open for approval")
    crm = crm or CRM(read_only=False, audit=lambda *args: store.audit(proposal_id, *args))
    kept = next((e["account"]["account_id"] for e in proposal["evidence"]["accounts"]), None)
    if survivor_id and survivor_id != kept and not any(a.get("done") for a in proposal["actions"]):
        if survivor_id not in proposal["evidence"].get("survivor_options", []):
            raise ValueError("that account is not one of the options for this case")
        proposal = _replan_with_survivor(store, proposal, crm, survivor_id)

    actions = proposal["actions"]
    refs = {"$" + a["ref"]: a["result_id"] for a in actions if a.get("done") and a["op"] == "create"}
    try:
        for action in actions:
            if action.get("done"):
                continue
            fields = _resolve(action["fields"], refs)
            if action["op"] == "update":
                live = crm.get_account(action["account_id"])
                drift = {k: live.get(k) for k, expected in action["before"].items()
                         if (live.get(k) or "") != (expected or "") and (live.get(k) or "") != (fields[k] or "")}
                if drift:
                    raise StaleProposal(f"{live['name']} changed in the CRM since this was proposed: {drift}")
                if "parent_id" in fields and live.get("parent_id") != fields["parent_id"] and is_billing_locked(live):
                    raise StaleProposal(f"{live['name']} now has revenue and open AR; billing SOP blocks the parent change")
                if "duplicate_of_account" in fields and not live.get("duplicate_of_account") and is_billing_locked(live):
                    raise StaleProposal(f"{live['name']} now has revenue and open AR; billing needs it preserved, not retired as a duplicate")
                changes = {k: v for k, v in fields.items() if (live.get(k) or "") != (v or "")}
                if set(changes) - {"note"}:
                    crm.update_account(action["account_id"], changes)
                action["result_id"] = action["account_id"]
            else:  # create
                existing = [a for a in crm.list_accounts() if a["parent_id"] == fields["parent_id"]
                            and not a.get("duplicate_of_account") and same_address(a, fields)]
                if existing:  # an earlier attempt already created it
                    action["result_id"] = existing[0]["account_id"]
                else:
                    created = crm.create_account(fields)
                    action["result_id"] = created.get("account_id") or created.get("data", {}).get("account_id")
                    if not action["result_id"]:
                        raise CRMError(f"create returned no account_id: {created}")
                refs["$" + action["ref"]] = action["result_id"]
            action["done"] = True
            action["sent"] = fields
            store.save_progress(proposal_id, actions)
    except StaleProposal as error:
        store.save_progress(proposal_id, actions)
        store.decide(proposal_id, "superseded", note, str(error))
        raise
    except CRMError as error:
        store.save_progress(proposal_id, actions)
        store.decide(proposal_id, "failed", note, str(error))
        raise
    store.decide(proposal_id, "applied", note)
    _record_history(store, store.get_proposal(proposal_id))
    return store.get_proposal(proposal_id)


def reject_proposal(store, proposal_id, note=""):
    proposal = store.get_proposal(proposal_id)
    if proposal is None or proposal["status"] != "pending":
        raise ValueError("proposal is not pending")
    store.decide(proposal_id, "rejected", note)
    return store.get_proposal(proposal_id)


def _record_history(store, proposal):
    """One ownership-history row per applied change: who owned what, under which
    name, and when we detected and applied it."""
    target = config.TARGET_PARENT_NAME
    site = proposal["evidence"].get("site") or {}
    snapshots = {e["account"]["account_id"]: e["account"] for e in proposal["evidence"]["accounts"]}
    base = {"detected_at": proposal["created_at"], "applied_at": now(), "proposal_id": proposal["id"],
            "source_url": site.get("url", config.BASE_URL + "/communities")}
    for action in proposal["actions"]:
        sent, account_id = action.get("sent", {}), action["result_id"]
        before = snapshots.get(account_id, {})
        if action["op"] == "create":
            store.add_history(account_id=account_id, event="account created", current_name=sent["name"],
                              current_parent=target, detail=proposal["summary"], **base)
        elif "chow_current_account" in sent:
            successor = snapshots.get(sent["chow_current_account"], {})
            store.add_history(account_id=account_id, event="change of ownership", former_name=before.get("name"),
                              former_parent=before.get("parent"), current_name=successor.get("name") or site.get("name"),
                              current_parent=successor.get("parent") or target,
                              related_account_id=sent["chow_current_account"],
                              detail="Old account preserved for billing; linked to the current account.", **base)
        elif "duplicate_of_account" in sent:
            store.add_history(account_id=account_id, event="duplicate retired", former_name=before.get("name"),
                              former_parent=before.get("parent"), related_account_id=sent["duplicate_of_account"],
                              detail="Stale copy marked Inactive.", **base)
        elif sent.get("status") == "Needs Review":
            store.add_history(account_id=account_id, event="left operator website", former_name=before.get("name"),
                              former_parent=before.get("parent"), detail="New owner unknown; flagged Needs Review.", **base)
        elif "parent_id" in sent or "name" in sent:
            store.add_history(
                account_id=account_id,
                event=" + ".join(label for key, label in (("parent_id", "re-parented"), ("name", "renamed")) if key in sent),
                former_name=before.get("name"), current_name=sent.get("name", before.get("name")),
                former_parent=before.get("parent"), current_parent=target if "parent_id" in sent else before.get("parent"),
                detail=proposal["summary"], **base)
        else:
            store.add_history(account_id=account_id, event="field correction", former_name=before.get("name"),
                              current_name=before.get("name"), former_parent=before.get("parent"),
                              current_parent=before.get("parent"), detail=proposal["summary"], **base)
