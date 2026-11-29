"""Cron admission and receipt handling for existing same-profile local sessions."""
from __future__ import annotations

import hashlib
import json
import logging
import uuid
from typing import Optional

from hermes_constants import get_hermes_home

logger = logging.getLogger(__name__)


def record_delivery_verification(job: dict, unverified_targets: list) -> None:
    """Persist uncertain targets, queued admission receipts and whether no target was reached."""
    new_value = list(unverified_targets) or None
    receipts = {**job.get("_bot_chat_delivery_receipts", {}),
                **{f"session:{sid}": receipt for sid, receipt in
                   job.get("_session_delivery_receipts", {}).items()}}
    queued = {target: {"delivery_id": receipt["delivery_id"], "status": receipt["status"]}
              for target, receipt in receipts.items()
              if receipt["status"] in ("queued", "claimed")} or None
    values = {key: value for key, value in {
        "last_delivery_unverified": new_value, "last_delivery_queued": queued,
        "last_delivery_reached_none": job.pop("_delivery_reached_none", None) or None,
    }.items() if (job.get(key) or None) != value}
    if not values:
        return
    job.update(values)
    try:
        from cron.jobs import update_job
        update_job(job["id"], values)
    except Exception as exc:
        logger.debug("Job '%s': could not record delivery verification: %s", job.get("id"), exc, exc_info=True)


def parse_session_deliver_token(part: str) -> Optional[str]:
    """Return the id from a nonempty ``session:<id>`` token, or None for other tokens."""
    raw = (part or "").strip()
    return (raw[len("session:"):].strip() or None) if raw.lower().startswith("session:") else None


def _refusal_receipt(exc: Exception, key: str) -> dict:
    """Normalize known final refusals; propagate retryable and unknown outcomes."""
    from persistence.core.errors import AuthorityRefusal
    from hermes_cli.gateway_client import GatewayRPCError
    from tui_gateway.session_wake import _ADMISSION_REFUSALS, _FINAL_REFUSALS

    if isinstance(exc, AuthorityRefusal):
        reason = exc.reason
    elif isinstance(exc, GatewayRPCError):
        reason = (exc.data or {}).get("reason") or str(exc)
    else:
        raise exc
    if reason not in _FINAL_REFUSALS and reason not in _ADMISSION_REFUSALS:
        raise exc
    return {"status": "failed", "reason": reason, "delivery_id": key}


def deliver_to_session_target(job: dict, content: str, session_id: str, *, deliver=None) -> dict:
    """Admit cron output once per execution and destination; park pre-dial failures only."""
    from cron import scheduler_delivery as delivery
    from cron.bot_chat_legacy import defer
    from hermes_cli.gateway_client import GatewayRPCError
    from persistence.core.errors import AuthorityRefusal
    from tools.bot_live_delivery import PreDialError, deliver_to_session, read_delivery_result

    home = get_hermes_home().resolve()
    run_id = job.setdefault("_bot_chat_run_id", job.get("execution_id") or uuid.uuid4().hex)
    key = hashlib.sha256(json.dumps(
        ["cron", str(home), job["id"], run_id, session_id],
        separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()
    message = delivery.bot_chat_message(job, content)
    for_failure = bool(job.get("_session_delivery_for_failure"))
    category = "diagnostic" if for_failure else "result"
    receipt = read_delivery_result(home, key)
    if receipt is None:
        try:
            receipt = (deliver or deliver_to_session)(
                home, session_id, message, delivery_id=key,
                notification_category=category, source="cron")
        except PreDialError:
            defer(key, {**job, "_session_delivery_target": session_id}, content, home, for_failure=for_failure)
            receipt = {"status": "queued", "delivery_id": key}
        except (AuthorityRefusal, GatewayRPCError) as exc:
            # Known refusals are final; unknown wire outcomes retain the same retry identity.
            receipt = _refusal_receipt(exc, key)
    if (receipt.get("message", message) != message
            or receipt.get("notification_category", category) != category
            or receipt.get("wake_source", "cron") != "cron"
            or receipt.get("wake_target", session_id) != session_id):
        raise ValueError("delivery id already belongs to a different payload")
    receipt = {**receipt, "delivery_id": key}
    job.setdefault("_session_delivery_receipts", {})[session_id] = receipt
    logger.info("Job '%s': source=cron session_id=%s delivery_id=%s status=%s",
                job["id"], session_id, key, receipt["status"])
    return receipt


def dispatch_session_target(job: dict, content: str, session_id: str, *, for_failure: bool,
                            delivery_errors: list, unverified_targets: list) -> bool:
    """Dispatch one session target and account for accepted, failed and uncertain receipts."""
    from cron import scheduler_delivery as delivery

    job["_session_delivery_for_failure"] = for_failure
    try:
        receipt = delivery.deliver_to_session_target(job, content, session_id)
        status = receipt["status"]
        if status not in ("settled", "queued", "claimed"):
            error = f"session:{session_id} {status} (receipt {receipt['delivery_id']})"
            delivery_errors.append(error)
            if status == "ambiguous":
                unverified_targets.append(error)
        return status in ("settled", "queued", "claimed", "ambiguous")
    except Exception:
        logger.exception("Job '%s': session:%s delivery unverified", job["id"], session_id)
        error = f"session:{session_id} delivery unverified"
        delivery_errors.append(error)
        unverified_targets.append(error)
        return True  # An unknown outcome may have reached the authority.
    finally:
        job.pop("_session_delivery_for_failure", None)
