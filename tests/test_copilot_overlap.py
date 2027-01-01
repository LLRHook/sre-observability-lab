"""Exercise concurrent deliveries and recoveries with in-process fakes only."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

import pytest

from copilot.models import IncidentStatus
from copilot.pipeline import ApprovalError
from tests.conftest import make_alert, make_webhook


def test_simultaneous_notifications_claim_one_episode(lab):
    def deliver(status):
        gate.wait(timeout=10)
        return lab.pipeline.handle_webhook(make_webhook(make_alert(status=status)))

    for status in ("firing", "resolved"):
        gate = Barrier(8)
        with ThreadPoolExecutor(max_workers=8) as pool:
            replies = list(pool.map(deliver, [status] * 8))
        [incident] = lab.store.list()
        if status == "firing":
            assert sum(len(r["created"]) for r in replies) == 1
            assert [item for r in replies for item in r["deduped"]] == [incident.id] * 7
        else:
            assert sum(len(r["resolved"]) for r in replies) == 1
            assert incident.status == IncidentStatus.RESOLVED


def test_recovery_during_context_does_not_resurrect_incident(lab, monkeypatch):
    started, ready = Event(), Event()
    original = lab.logs.search

    def wait_for_recovery(body):
        started.set()
        assert ready.wait(5)
        return original(body)

    monkeypatch.setattr(lab.logs, "search", wait_for_recovery)
    send = lab.pipeline.handle_webhook
    with ThreadPoolExecutor(max_workers=1) as pool:
        firing = pool.submit(send, make_webhook(make_alert()))
        assert started.wait(5)
        try:
            [inc_id] = send(make_webhook(make_alert(status="resolved")))["resolved"]
        finally:
            ready.set()
        assert firing.result(timeout=5)["created"] == [inc_id]
    incident = lab.store.get(inc_id)
    assert incident.status == IncidentStatus.RESOLVED and incident.triage is None
    assert "triage_skipped" in lab.audit_path.read_text()
    assert "triage_note" not in lab.audit_path.read_text()
    assert not lab.executor.calls


def test_delayed_recovery_cannot_close_next_episode(lab):
    send = lab.pipeline.handle_webhook
    [first] = send(make_webhook(make_alert()))["created"]
    old = make_alert(status="resolved")
    old.startsAt = "2026-10-23T12:00:00+02:00"  # same instant
    assert send(make_webhook(old))["resolved"] == [first]
    latest = make_alert()
    latest.startsAt = "2026-10-23T10:45:00Z"
    [second] = send(make_webhook(latest))["created"]
    assert send(make_webhook(old))["resolved"] == []
    assert lab.store.find_active(latest.fingerprint).id == second
    assert first != second


def test_closed_incident_forbids_new_decisions(lab):
    send = lab.pipeline.handle_webhook
    [inc_id] = send(make_webhook(make_alert()))["created"]
    send(make_webhook(make_alert(status="resolved")))
    with pytest.raises(ApprovalError, match="resolved"):
        lab.pipeline.approve(inc_id, "Ada", 0, dry_run=False)
    with pytest.raises(ApprovalError, match="resolved"):
        lab.pipeline.reject(inc_id, "Ada", "late")
    assert not lab.executor.calls
    assert not lab.store.get(inc_id).approvals


def test_execution_finishes_after_recovery(lab, monkeypatch):
    send = lab.pipeline.handle_webhook
    [inc_id] = send(make_webhook(make_alert()))["created"]
    execute = lab.executor.execute

    def delayed(action, dry_run):
        send(make_webhook(make_alert(status="resolved")))
        return execute(action, dry_run)

    monkeypatch.setattr(lab.executor, "execute", delayed)
    lab.pipeline.approve(inc_id, "Ada", 0, dry_run=True)
    assert lab.store.get(inc_id).status == IncidentStatus.RESOLVED
    assert "resolved_during_execution" in lab.audit_path.read_text()
