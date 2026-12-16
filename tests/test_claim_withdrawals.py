"""The reviewed withdrawal list (ADR 0070): a listed claim is held, and its catalyst unpublished."""

from datetime import date, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from catalyst.alerts import _extract_problems  # pyright: ignore[reportPrivateUsage]
from catalyst.api.access import Access
from catalyst.api.read import catalyst as read_catalyst
from catalyst.api.read import published
from catalyst.cli import decide_after_checks, withdrawals_waiting
from catalyst.export import build_export
from catalyst.publish.gate import Decision
from catalyst.publish.indication import write_indications
from catalyst.publish.run import decide_claims
from catalyst.publish.withdrawals import (
    DEFAULT_PATH,
    Withdrawal,
    WithdrawalError,
    load_withdrawals,
    resolve,
    withdraw,
    withdrawals_pending,
)
from catalyst.publish.write import WITHDRAWN_EVENT, publish_claims
from catalyst.schemas import (
    Catalyst,
    CatalystChange,
    ClaimCheck,
    ClaimDecision,
    GateDecision,
    IndicationAttempt,
    IndicationResult,
    SourceTier,
)
from catalyst.snapshots import LocalSnapshotStore
from conftest import truncate_all
from test_publish_writer import NOW, OCT_14, OCT_16, VERIFIER_MODEL, World


def _entry(claim: UUID | str, reason: str = "the date has passed") -> Withdrawal:
    text = claim.hex[:8] if isinstance(claim, UUID) else claim
    return Withdrawal(claim=text, reason=reason, evidence="own source", added=date(2026, 11, 24))


@pytest.fixture
def world(session_factory: sessionmaker[Session], tmp_path: Path) -> World:
    return World(session_factory, LocalSnapshotStore(tmp_path))


def _publish(world: World, *entries: Withdrawal, days: int = 0) -> dict[str, Any]:
    at = NOW + timedelta(days=days)
    report = publish_claims(
        world.factory, world.store, lambda: at, verifier_model=VERIFIER_MODEL, withdrawals=entries
    )
    return report.summary()


# --- The list itself ---


def test_the_shipped_list_reads_and_names_each_reviewed_claim() -> None:
    entries = load_withdrawals(DEFAULT_PATH)
    assert [e.claim for e in entries] == [
        "04157d4b", "7d2dd75b", "6adfe759", "c6b6be58", "dbe1d11b", "274e2311", "44f4eb8e", "b5e4fea1",
        "0ab19edd-b118-45c3-8072-5ba268b82479", "eb4d7ce8-57b8-4df9-87de-d10fe82c010f",
        "96f28b6e-2ea2-4afc-8958-0d2e563b59cf", "c3ddf620-b734-4171-afcb-f3f41fdd6b29",
        "cf727e73-4231-435a-990a-fef9994db3b2", "e7bd09fa-eaef-4034-9eba-2609852ff512",
        "2ccc4ee2-846e-45fe-8886-2932c7becb41",
        "9fdf4f20-b3cf-4a2f-9000-974edb5898ec", "06dcbad8-1f08-45c3-ba2d-92f5c0b92de4",
        "e82cd120-a56a-4da9-a5bd-ea58cb778f41", "47e55a67-b917-45c6-9b4a-4db0752fe4a0",
        "15410cfa-c5e5-49aa-af52-6823fefcf73a", "8aa0095b-6759-4ce8-86af-20b868fb8593",
        "78a357d7-2238-4147-84e9-e02552abf26c", "1824975c-7f32-484b-a9c8-6ae19d1dfc8c",
        "dc084beb-d436-4171-bea1-8c6957ac130c",
        "d42c3508-a3c4-4f8b-9747-c3ba2261a7f9", "f24f7120-05d1-46a7-8d22-1640150aa960",
        "70008847-8b74-4e4f-a724-cda3f6417fa7", "edce67c4-c980-4a80-b797-ad0eeb3d5ff7",
        "be48effc-0004-4744-89df-63d96a09dd10",
        "7793715d-1a33-44c0-b0f5-2af48fbb1dc5",
        "f763b6d4-b2a0-497d-adad-e232a9dca401", "6e61c91f-f130-4720-ad5c-62a26e62f608",
        "f4e99f19-70df-4065-97da-945ccd681a90",
        "380d1881-8669-4455-be4d-94ea58d6a124", "5ee6f274-5cd9-4433-b180-54781cf43e59",
        "3731940b-452d-4ddf-9b7a-6f38983a4219", "fbd8fff9-4ef7-4585-9790-6706ed8d355e",
        "d38df84e-245c-440c-8242-d1a5af501119", "4870b826-b011-4555-a15c-1b3940990d04",
        "0f516ca6-199a-4120-9a33-3ad782eb2e19", "6453c6c8-a427-4d48-b9af-285c21294232",
        "a7bcc850-3a6d-43ee-b94a-3c97906a9339", "f28040be-1330-4ec9-b809-6fc99826476c",
        "8c086fef-c388-4588-8b8d-b45e047d5657", "68109c9d-efbe-4962-9e12-aa0faa2fd291",
        "c20da50f-bc27-42bf-a747-18e1325ed413", "1803cd9e-853c-4aca-8ad5-475d06836cab",
        "0f0a2611-33ec-4f69-b58c-0820a9eff249", "949fda60-9fb6-4a9b-addf-0b2e7dc3b8f7",
        "5b3dd7cb-8a07-4872-b50c-d87f8392b296", "057abc99-0e16-472e-ac72-02f2f71a5d53",
        "3723f9e3-7ce4-4d39-a2ad-ad7593020712", "34e6fcb1-6614-46ff-9d1d-5bf6d4e587d9",
        "df1dc6ee-5a08-4b54-b9f4-b7afbf7fbdf1", "ce25e30e-ecc4-4b19-9122-467b542f1d5d",
        "c77e61fa-bcf1-413a-8692-8914a4310bc3", "2726023a-b34b-4e0c-89e1-acd647ab9408",
        "44b18ef3-62f0-40ef-90a1-daaefb1dc1ed", "ad0f1a63-1767-43ca-8eb1-922801238e1d",
        "1b2ca0e9-55ba-472a-82f6-33f2bd42e33f", "95dde229-0660-44cb-8696-eb3cf0ab3af4",
        "e16d21a2-a0d7-445e-890b-423603f706c3", "65f8d02b-d88d-4189-a829-9abfcd5e93f6",
        "f01dcb60-279b-45b0-bd71-05de50c68a86", "cec6a204-8896-48ee-a390-32e3e5d8951a",
        "28861bd2-e173-4a46-bfbe-9aef94e3dede", "c8a6d416-2f9e-49ce-ab33-ebdb752a7b3f",
        "1cdadc40-0f19-4a20-b097-19d7368b6e37", "ef381aac-e2df-471a-945c-0957308db3e4",
        "60010198-e80c-4def-842b-00d761b94374", "ed1e0697-720e-494f-8636-1017cf124377",
        "3d569767-bb07-4058-aca1-24dc239f098f", "e98d2569-a8fc-4e2f-bba8-4dafaa66faa4",
        "118125fb-4ef5-422a-b750-a1a6305a6fd6", "10dafe65-ff11-49b3-a1c2-0c2812709042",
        "676255b6-bc31-41ad-aa65-728789f9164a", "830a5bd7-7f51-4e50-aa89-0b8739df108c",
        "29a3fba5-7e6d-4dc7-874c-c58dd01748fe", "cab7255e-97b7-492e-829b-e5d702dd8b2e",
        "8ae23d2f-7ee8-4993-a03f-df0dec154984", "0fc13b1e-ca16-458d-81ec-2c0d0e9d20ca",
        "a273b495-c385-4337-8234-1eb0e9273984", "abdaa876-c5bb-41dc-8607-723ed2701066",
        "07a8fbb7-5d81-4580-b39d-13f1df45e6e6",
        "2c2214d2-2047-402a-9815-d8351a36e7cf", "a1e8a4c2-c113-4416-b293-3004bb1e45f6",
        "dd6701f4-0350-4030-99a3-a33e00863dd0",
    ]  # fmt: skip
    accepted = (
        date(2026, 11, 24), date(2026, 11, 25), date(2026, 11, 30), date(2026, 12, 7),
        date(2026, 12, 16),
    )  # fmt: skip
    assert all(e.reason and e.added in accepted for e in entries)


def test_a_prefix_shorter_than_eight_or_a_malformed_file_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="pattern"):
        _entry("04157d4")
    bad = tmp_path / "bad.toml"
    bad.write_text('[[withdrawal]]\nclaim = "04157d4b"\n')
    with pytest.raises(WithdrawalError):
        load_withdrawals(bad)
    with pytest.raises(WithdrawalError):
        load_withdrawals(tmp_path / "missing.toml")


def test_a_full_id_or_a_unique_prefix_names_its_claim() -> None:
    one, two = UUID("04157d4b-0000-4000-8000-000000000001"), UUID("04157d4c-0000-4000-8000-000000000002")
    assert resolve([_entry(one)], [one, two]) == {one: _entry(one)}
    full = Withdrawal(claim=str(two), reason="r", evidence="own source", added=date(2026, 11, 24))
    assert resolve([full], [one, two]) == {two: full}


def test_a_prefix_naming_no_claim_or_several_fails_loudly() -> None:
    one, two = UUID("04157d4b-0000-4000-8000-000000000001"), UUID("04157d4b-0000-4000-8000-000000000002")
    with pytest.raises(WithdrawalError, match="names 2 claims"):
        resolve([_entry("04157d4b")], [one, two])
    with pytest.raises(WithdrawalError, match="names 0 claims"):
        resolve([_entry("ffffffff")], [one, two])


def test_a_withdrawal_only_ever_holds() -> None:
    held = withdraw(Decision(GateDecision.PUBLISH), _entry(uuid4(), "stale"))
    assert (held.decision, held.reasons) == (GateDecision.REVIEW, ("withdrawn after review: stale",))
    assert withdraw(Decision(GateDecision.REVIEW), None) == Decision(GateDecision.REVIEW)


# --- The gate and the writer ---


def test_a_withdrawn_claim_is_held_by_the_gate_and_never_published(world: World) -> None:
    claim = world.claim("second half of 2027")
    decide_claims(world.factory, world.store, lambda: NOW, [_entry(claim, "superseded")])
    (row,) = world.rows(ClaimDecision)
    assert (row.decision, row.reasons) == (GateDecision.REVIEW, ["withdrawn after review: superseded"])


def test_a_stale_publish_decision_is_still_held_by_the_writer(world: World) -> None:
    claim = world.claim("second half of 2027")  # marked to publish before the entry was added
    summary = _publish(world, _entry(claim))
    assert (summary["catalysts_created"], summary["held_on_recheck"]) == (0, 1)
    assert world.rows(Catalyst) == []


def test_a_published_claim_is_unpublished_once_with_the_change_in_its_history(world: World) -> None:
    claim = world.claim("second half of 2027")
    assert _publish(world)["catalysts_created"] == 1
    (live,) = world.rows(Catalyst)
    assert _publish(world, _entry(claim), days=1)["catalysts_withdrawn"] == 1
    (row,) = world.rows(Catalyst)
    assert row.status == "withdrawn"
    (change,) = [c for c in world.rows(CatalystChange) if c.field == "status" and c.old_value is not None]
    assert (change.old_value, change.new_value, change.claim_id, change.is_correction) == (
        "upcoming", "withdrawn", claim, True
    )  # fmt: skip
    before = len(world.rows(CatalystChange))
    assert _publish(world, _entry(claim), days=2)["catalysts_withdrawn"] == 0  # safe to re-run
    assert len(world.rows(CatalystChange)) == before
    with world.factory() as session:
        assert read_catalyst(session, live.id, Access.PAID) is None
        assert published(session) == []  # the digest is built from these (catalyst.outreach.digest)
    decide_claims(world.factory, world.store, lambda: NOW, [_entry(claim)])
    with world.factory() as session:
        export = build_export(session, NOW, include_held=True)
    assert (export["catalysts"], export["held"], export["counts"]["published"]) == ([], [], 0)


def test_a_bad_entry_stops_the_run_and_raises_an_alert(world: World) -> None:
    world.claim("second half of 2027")
    with pytest.raises(WithdrawalError):
        _publish(world, _entry("ffffffff"))
    assert world.rows(Catalyst) == []
    # The shipped list names claims this test database lacks: the pipeline reports an error.
    decisions = decide_after_checks(world.factory, world.store, {})
    assert "error" in decisions
    assert "The publish decisions did not finish." in _extract_problems({"decisions": decisions})


# --- A withdrawn event does not come back (Opus review of PR #151) ---


def test_an_older_claim_about_the_same_event_does_not_bring_it_back(world: World) -> None:
    first = world.claim("second half of 2027", published=OCT_14)
    older = world.claim("second half of 2027", published=OCT_14 - timedelta(days=1))
    assert _publish(world)["catalysts_created"] == 1  # the older one stays marked, never cited
    summary = _publish(world, _entry(first), days=1)
    assert (summary["catalysts_withdrawn"], summary["catalysts_created"]) == (1, 0)
    assert summary["top_reasons"] == {WITHDRAWN_EVENT: 1}
    held = [r for r in world.rows(ClaimCheck) if r.claim_id == older and r.check_name == "safe_to_write"]
    assert [(r.outcome, r.reason) for r in held] == [("fail", WITHDRAWN_EVENT)]
    assert _publish(world, _entry(first), days=2)["catalysts_created"] == 0
    assert [row.status for row in world.rows(Catalyst)] == ["withdrawn"]


def test_a_later_release_repeating_the_stale_date_does_not_bring_it_back(world: World) -> None:
    first = world.claim("second half of 2027", published=OCT_14)
    assert _publish(world)["catalysts_created"] == 1
    world.claim("second half of 2027", published=OCT_16)  # same dates: never recorded against it
    assert _publish(world)["not_written_same_dates"] == 1
    summary = _publish(world, _entry(first), days=1)
    assert (summary["catalysts_withdrawn"], summary["catalysts_created"]) == (1, 0)
    assert summary["top_reasons"] == {WITHDRAWN_EVENT: 1}
    assert _publish(world, _entry(first), days=2)["catalysts_created"] == 0
    assert [row.status for row in world.rows(Catalyst)] == ["withdrawn"]


def test_only_a_release_published_after_the_withdrawal_may_publish_the_event_again(world: World) -> None:
    first = world.claim("second half of 2027", published=OCT_14)
    _publish(world)
    _publish(world, _entry(first), days=1)  # withdrawn on Oct 19
    world.claim("first half of 2028", published=NOW + timedelta(days=3))
    assert _publish(world, _entry(first), days=4)["catalysts_created"] == 1
    assert sorted(row.status for row in world.rows(Catalyst)) == ["upcoming", "withdrawn"]


_RELEASES = st.lists(
    st.tuples(
        st.integers(min_value=0, max_value=20),  # days before NOW
        st.sampled_from([SourceTier.REGULATOR_OR_SEC, SourceTier.COMPANY_SITE, SourceTier.WIRE]),
        st.sampled_from(["second half of 2027", "fourth quarter of 2027", "December 2027"]),
    ),
    min_size=1,
    max_size=5,
)


@settings(max_examples=25, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(releases=_RELEASES, pick=st.integers(min_value=0, max_value=10))
def test_a_withdrawn_event_never_reappears_from_releases_before_the_withdrawal(
    session_factory: sessionmaker[Session], engine: Engine, tmp_path: Path, releases: list[Any], pick: int
) -> None:
    """Any same-event releases published before the withdrawal: two runs later, nothing is live."""
    truncate_all(engine)
    world = World(session_factory, LocalSnapshotStore(tmp_path))
    for days, tier, text in releases:
        world.claim(text, published=NOW - timedelta(days=days), tier=tier)
    _publish(world)
    cited = sorted({c.claim_id for c in world.rows(CatalystChange)}, key=str)
    if not cited:
        return  # nothing was published, so nothing can come back
    entry = _entry(cited[pick % len(cited)])
    for day in (1, 2):
        _publish(world, entry, days=day)
        assert {row.status for row in world.rows(Catalyst)} == {"withdrawn"}


def test_no_indication_is_written_to_a_withdrawn_catalyst(world: World) -> None:
    claim = world.claim("second half of 2027")
    _publish(world)
    (live,) = world.rows(Catalyst)
    _publish(world, _entry(claim), days=1)
    attempt = IndicationAttempt(
        catalyst_id=live.id,
        claim_id=claim,
        outcome=IndicationResult.FOUND,
        indication_claim_id=claim,
        reader_prompt_version="v1",
        checker_prompt_version="v1",
        reader_model="m",
        checker_model="m",
        attempted_at=NOW,
    )
    world.add(attempt)
    with world.factory.begin() as session:
        report = write_indications(session, world.store, NOW)
    assert (report.written, report.held) == (0, {})
    assert world.rows(Catalyst)[0].indication_id is None


def test_a_skipped_decision_with_withdrawals_waiting_raises_an_alert(world: World) -> None:
    claim = world.claim("second half of 2027")
    with world.factory() as session:
        assert withdrawals_pending(session, [_entry(claim)]) == 1  # still marked to publish
    _publish(world, _entry(claim))
    decide_claims(world.factory, world.store, lambda: NOW, [_entry(claim)])
    with world.factory() as session:
        assert withdrawals_pending(session, [_entry(claim)]) == 0
    decisions = {"skipped": "a check ran out of time", "withdrawals_waiting": 2}
    (problem,) = _extract_problems({"decisions": decisions})
    assert "2 claims on the withdrawal list" in problem
    stopped = decide_after_checks(world.factory, world.store, {"drug": {"stopped_for_time": True}})
    assert "withdrawals_waiting" not in stopped  # counted by the caller, from the shipped list:
    # it names claims this test database lacks, so the count cannot be read, and the alert says so.
    counted = withdrawals_waiting(world.factory, stopped)
    assert counted == stopped | {"withdrawals_unchecked": True}
    assert "could not be checked" in _extract_problems({"decisions": counted})[0]
    assert withdrawals_waiting(world.factory, {"error": "x"}) == {"error": "x"}
