"""Comment reconciliation on a fake table (ARCH §3.3).

Exercises `common.reconcile.reconcile` — fully-paginated, shape-validated
comment listing + exact-marker match + deterministic adoption/deletion +
creation lease (`attribute_not_exists(comment_id)` + claim condition).

Mapping (ARCH §3.3 clause → test):

* exactly one marker match → adopt →
  `test_single_marker_match_is_adopted_and_persisted`
* multiple matches → lowest comment ID wins, extras deleted →
  `test_lowest_comment_id_wins_with_extras_deleted`
* listing spans pages (a full page implies more) →
  `test_listing_is_fully_paginated_before_matching`
* adopted comment vanished between list and PATCH → re-list round →
  `test_vanished_winner_retries_with_fresh_listing`
* creation-lease race → loser adopts winner's comment →
  `test_creation_lease_race_loser_adopts_winner`
* winner path (lease → POST → persist → re-check) →
  `test_creation_lease_winner_posts_persists_and_rechecks`
* unparseable list → non-retryable `ReconcileError("list_unreadable")` →
  `test_unparseable_*` (three shapes)

Ports (duck-typed — fakes mirror these exactly):

* table: `get_item(pk) -> dict | None` (copy semantics),
  `update_item(Key=..., UpdateExpression=..., ConditionExpression=...,
  ExpressionAttributeNames=..., ExpressionAttributeValues=...)` raising
  `common.protocol.ConditionalCheckFailed` when the condition does not hold.
  `FakeTable` below evaluates EXACTLY the two condition strings the module
  emits (finalize-shaped adopt persist + creation lease) and raises
  ValueError on anything else — a condition-string change must break tests,
  never pass silently (same discipline as `dynamodb_stub.py`).
* `list_page(page) -> parsed JSON value` (page numbers from 1): one GitHub
  list-comments page; the module owns pagination.
* `create_comment(body) -> int` (POST), `update_comment(id, body)` (PATCH,
  raising `CommentNotFound` when the target vanished),
  `delete_comment(id)` (DELETE).

All tests are deterministic: fixed clock (`NOW`), scripted list rounds, no
sleeps.
"""

import logging

import pytest

from common.marker import build_marker
from common.protocol import ConditionalCheckFailed
from common.reconcile import (
    MAX_PAGES,
    PER_PAGE,
    CommentNotFound,
    ReconcileError,
    _clear_dead_comment_id,
    _list_all,
    reconcile,
)

REPO = "octo-org/hello-world"
PR_NUMBER = 42
PK = "review:octo-org/hello-world#42"
MARKER = build_marker(REPO, PR_NUMBER)
OTHER_MARKER = build_marker(REPO, 43)
SHA_B = "bb" * 20
GUID_A = "11111111-1111-4111-8111-111111111111"
GUID_B = "22222222-2222-4222-8222-222222222222"
NOW = 1_750_000_000
CONTENT = "fresh review content " + MARKER
UPDATED_AT = "2026-09-12T10:00:00Z"

_FINALIZE_CONDITION = "head_sha = :reviewed AND generation = :gen AND claim_owner = :owner"
_CREATION_LEASE_CONDITION = (
    "head_sha = :reviewed AND generation = :gen "
    "AND (claim_until < :now OR attribute_not_exists(claim_owner) "
    "OR claim_owner = :owner) AND attribute_not_exists(comment_id)"
)
_CLEAR_COMMENT_WITH_OWNER = (
    "head_sha = :reviewed AND generation = :gen AND comment_id = :dead "
    "AND claim_owner = :claim_owner"
)
_CLEAR_COMMENT_WITHOUT_OWNER = (
    "head_sha = :reviewed AND generation = :gen AND comment_id = :dead "
    "AND attribute_not_exists(claim_owner)"
)


def _comment(comment_id, body=CONTENT):
    return {"id": comment_id, "body": body}


class FakeTable:
    """Minimal table double evaluating exactly the two reconcile conditions."""

    def __init__(self):
        self.items = {}
        self.updates = []

    def get_item(self, pk):
        item = self.items.get(pk)
        return dict(item) if item is not None else None

    def update_item(
        self,
        *,
        Key,
        UpdateExpression,
        ConditionExpression,
        ExpressionAttributeNames=None,
        ExpressionAttributeValues=None,
    ):
        pk = Key["pk"]
        self.updates.append(ConditionExpression)
        current = self.items.get(pk)
        values = ExpressionAttributeValues or {}
        if not _holds(ConditionExpression, current, values):
            raise ConditionalCheckFailed(f"condition not met: {ConditionExpression} (pk={pk})")
        item = dict(current) if current is not None else {"pk": pk}
        names = ExpressionAttributeNames or {}
        if UpdateExpression.startswith("REMOVE "):
            for attr in UpdateExpression[len("REMOVE ") :].split(", "):
                item.pop(names.get(attr, attr), None)
        else:
            set_part, sep, remove_part = UpdateExpression[4:].partition(" REMOVE ")
            assert UpdateExpression.startswith("SET ")
            for clause in set_part.split(", "):
                attr, _, placeholder = clause.partition(" = ")
                item[names.get(attr, attr)] = values[placeholder]
            if sep:
                for attr in remove_part.split(", "):
                    item.pop(names.get(attr, attr), None)
        self.items[pk] = item
        return {"Attributes": dict(item)}


def _holds(condition, current, values):
    if condition == _FINALIZE_CONDITION:
        return (
            current is not None
            and current.get("head_sha") == values[":reviewed"]
            and current.get("generation") == values[":gen"]
            and current.get("claim_owner") == values[":owner"]
        )
    if condition == _CREATION_LEASE_CONDITION:
        return (
            current is not None
            and current.get("head_sha") == values[":reviewed"]
            and current.get("generation") == values[":gen"]
            and (
                current.get("claim_until", 0) < values[":now"]
                or "claim_owner" not in current
                or current.get("claim_owner") == values[":owner"]
            )
            and "comment_id" not in current
        )
    if condition in (_CLEAR_COMMENT_WITH_OWNER, _CLEAR_COMMENT_WITHOUT_OWNER):
        if current is None:
            return False
        if (
            current.get("head_sha") != values[":reviewed"]
            or current.get("generation") != values[":gen"]
            or current.get("comment_id") != values[":dead"]
        ):
            return False
        if condition == _CLEAR_COMMENT_WITH_OWNER:
            return current.get("claim_owner") == values[":claim_owner"]
        return "claim_owner" not in current
    raise ValueError(f"unsupported condition expression: {condition!r}")


def _seed(table, *, owner, until, comment=None):
    item = {
        "pk": PK,
        "status": "CLAIMED",
        "generation": 2,
        "head_sha": SHA_B,
        "last_seen_sha": SHA_B,
        "claim_owner": owner,
        "claim_until": until,
        "updated_at": UPDATED_AT,
    }
    if comment is not None:
        item["comment_id"] = comment
    table.items[PK] = item
    return item


class ScriptedPorts:
    """GitHub-side doubles: scripted list rounds + recording CRUD calls."""

    def __init__(self, *, list_rounds, post_id=100):
        self._rounds = [list(r) for r in list_rounds]
        self._post_id = post_id
        self.list_calls = []
        self.created = []
        self.updated = []
        self.deleted = []
        self._vanish_once = []

    def vanish_once(self, comment_id):
        """Next `update_comment` of this id raises CommentNotFound (404 race)."""
        self._vanish_once.append(comment_id)

    def list_page(self, page):
        self.list_calls.append(page)
        if len(self._rounds) > 1:
            return self._rounds.pop(0)
        return list(self._rounds[0])

    def create_comment(self, body):
        self.created.append(body)
        return self._post_id

    def update_comment(self, comment_id, body):
        if comment_id in self._vanish_once:
            self._vanish_once.remove(comment_id)
            raise CommentNotFound(comment_id)
        self.updated.append((comment_id, body))

    def delete_comment(self, comment_id):
        self.deleted.append(comment_id)


def _run(table, ports, *, owner=GUID_A, content=CONTENT, **kwargs):
    return reconcile(
        repo_full_name=REPO,
        pr_number=PR_NUMBER,
        pk=PK,
        owner=owner,
        content=content,
        table=table,
        now=lambda: NOW,
        list_page=ports.list_page,
        create_comment=ports.create_comment,
        update_comment=ports.update_comment,
        delete_comment=ports.delete_comment,
        **kwargs,
    )


def test_single_marker_match_is_adopted_and_persisted():
    """Exactly one marker-bearing comment → PATCH it with fresh content,
    adopt (persist its id), no deletes, no POST."""
    table = FakeTable()
    _seed(table, owner=GUID_A, until=NOW + 100)
    ports = ScriptedPorts(
        list_rounds=[[_comment(11, "plain"), _comment(5), _comment(9, OTHER_MARKER)]]
    )
    assert _run(table, ports) == 5
    assert ports.updated == [(5, CONTENT)]
    assert ports.created == []
    assert ports.deleted == []
    item = table.items[PK]
    assert item["comment_id"] == 5
    assert item["status"] == "ACTIVE"


def test_lowest_comment_id_wins_with_extras_deleted():
    """Multiple matches → deterministically the lowest id; extras deleted;
    the decoy (other-PR marker) and plain comments are untouched."""
    table = FakeTable()
    _seed(table, owner=GUID_A, until=NOW + 100)
    ports = ScriptedPorts(
        list_rounds=[[_comment(9), _comment(3), _comment(11, "plain"), _comment(7, OTHER_MARKER)]]
    )
    assert _run(table, ports) == 3
    assert ports.updated == [(3, CONTENT)]
    assert ports.deleted == [9]
    assert table.items[PK]["comment_id"] == 3


def test_listing_is_fully_paginated_before_matching():
    """A full first page must not stop the listing: the winner on page 2
    is adopted, and the page-1 decoys are never mistaken for a match."""
    table = FakeTable()
    _seed(table, owner=GUID_A, until=NOW + 100)
    page1 = [{"id": 1000 + i, "body": "plain"} for i in range(PER_PAGE)]
    ports = ScriptedPorts(list_rounds=[page1, [_comment(9), _comment(3)]])
    assert len(page1) == PER_PAGE
    assert _run(table, ports) == 3
    assert ports.list_calls == [1, 2]  # full page 1 forces page 2; short page 2 stops
    assert ports.deleted == [9]


def test_vanished_winner_retries_with_fresh_listing():
    """PATCH of the adopted winner 404s (deleted between list and PATCH) →
    re-list round adopts the surviving marker comment; no POST."""
    table = FakeTable()
    _seed(table, owner=GUID_A, until=NOW + 100)
    ports = ScriptedPorts(list_rounds=[[_comment(5)], [_comment(7)]])
    ports.vanish_once(5)
    assert _run(table, ports) == 7
    assert ports.updated == [(7, CONTENT)]
    assert ports.created == []
    assert table.items[PK]["comment_id"] == 7


def test_creation_lease_winner_posts_persists_and_rechecks():
    """No marker comment → creation lease won → POST → persist → re-check
    lists again (straggler-free here, so no deletes)."""
    table = FakeTable()
    _seed(table, owner=GUID_A, until=NOW - 5)  # expired lease: acquirable
    ports = ScriptedPorts(list_rounds=[[], [_comment(100)]], post_id=100)
    assert _run(table, ports) == 100
    assert ports.created == [CONTENT]
    assert ports.updated == []
    assert ports.deleted == []
    assert _CREATION_LEASE_CONDITION in table.updates
    assert table.items[PK]["comment_id"] == 100
    assert ports.list_calls == [1, 1]  # initial list + post-persist re-check


def test_creation_lease_race_loser_adopts_winner():
    """B lists (empty) but loses the lease to live-holder A → B's lease
    write fails its condition → B re-runs, finds A's comment, adopts it.
    B never POSTs: exactly one comment is created. B's persist is refused
    by the finalize owner guard (B holds no lease), so the record
    keeps A's lease — adoption returns the id, persistence stays with the
    lease holder."""
    table = FakeTable()
    _seed(table, owner=GUID_A, until=NOW + 100)  # A holds a live lease
    ports = ScriptedPorts(list_rounds=[[], [_comment(100)]])
    assert _run(table, ports, owner=GUID_B) == 100
    assert ports.created == []  # loser never POSTs
    assert ports.updated == [(100, CONTENT)]
    assert "comment_id" not in table.items[PK]  # loser persists nothing
    assert table.items[PK]["claim_owner"] == GUID_A  # A's lease untouched


def test_unparseable_comment_entry_is_non_retryable():
    """A comment entry missing `body` poisons the whole listing: the
    unparseable list is the list-unreadable row — non-retryable."""
    table = FakeTable()
    _seed(table, owner=GUID_A, until=NOW + 100)
    ports = ScriptedPorts(list_rounds=[[{"id": 1}]])
    try:
        _run(table, ports)
    except ReconcileError as exc:
        assert exc.error_class == "list_unreadable"
    else:  # noqa: RET505 (assert-raises style would hide the error_class pin)
        raise AssertionError("expected ReconcileError")
    assert ports.created == []
    assert ports.updated == []


def test_non_list_payload_is_non_retryable():
    """A 200 whose body is not a comment array (e.g. an error dict) is
    likewise list-unreadable, never retried."""
    table = FakeTable()
    _seed(table, owner=GUID_A, until=NOW + 100)
    ports = ScriptedPorts(list_rounds=[[{"message": "oops"}]])
    try:
        _run(table, ports)
    except ReconcileError as exc:
        assert exc.error_class == "list_unreadable"
    else:
        raise AssertionError("expected ReconcileError")


def test_non_integer_comment_id_is_non_retryable():
    """A comment id of the wrong shape (bool/string) is unparseable —
    never silently skipped, never retried."""
    table = FakeTable()
    _seed(table, owner=GUID_A, until=NOW + 100)
    ports = ScriptedPorts(list_rounds=[[_comment(True)]])
    try:
        _run(table, ports)
    except ReconcileError as exc:
        assert exc.error_class == "list_unreadable"
    else:
        raise AssertionError("expected ReconcileError")


# --- issue 2: dead stored comment_id recovery ---


def test_deleted_dead_comment_id_is_cleared_before_creation_lease():
    """ACTIVE record with a stored comment id but no marker comment in the
    listing (deleted comment) → guarded REMOVE clears it, then the creation
    lease is won → POST → persist → re-check."""
    table = FakeTable()
    _seed(table, owner=GUID_A, until=NOW + 100, comment=555)
    table.items[PK]["status"] = "ACTIVE"
    ports = ScriptedPorts(list_rounds=[[], [_comment(100)]], post_id=100)
    assert _run(table, ports) == 100
    assert ports.created == [CONTENT]
    assert ports.updated == []
    assert table.items[PK]["comment_id"] == 100
    assert _CLEAR_COMMENT_WITH_OWNER in table.updates
    assert table.updates.index(_CLEAR_COMMENT_WITH_OWNER) < table.updates.index(
        _CREATION_LEASE_CONDITION
    )


def test_dead_comment_id_clear_without_claim_owner_uses_absence_guard():
    """A settled ACTIVE record has no claim_owner (finalize releases it):
    the REMOVE guard uses attribute_not_exists(claim_owner), then the lease
    sets the owner and the POST persists."""
    table = FakeTable()
    _seed(table, owner=GUID_A, until=NOW - 5, comment=555)
    table.items[PK]["status"] = "ACTIVE"
    table.items[PK].pop("claim_owner")
    ports = ScriptedPorts(list_rounds=[[], [_comment(100)]], post_id=100)
    assert _run(table, ports) == 100
    assert _CLEAR_COMMENT_WITHOUT_OWNER in table.updates
    assert ports.created == [CONTENT]
    assert table.items[PK]["comment_id"] == 100


def test_dead_comment_id_clear_race_never_overwrites_and_converges():
    """Between the clear read and its REMOVE a concurrent publisher
    persists a live id 777: the exact-id guard fails, the REMOVE is a
    no-op, the creation lease loses (id present), and the next listing
    round adopts + PATCHes 777 — never re-POSTing or clobbering it."""
    table = FakeTable()
    _seed(table, owner=GUID_A, until=NOW + 100, comment=555)
    table.items[PK]["status"] = "ACTIVE"
    original_update = table.update_item
    raced = {"done": False}

    def racing_update(**kwargs):
        if not raced["done"] and kwargs.get("UpdateExpression") == "REMOVE comment_id":
            raced["done"] = True
            table.items[PK]["comment_id"] = 777
        return original_update(**kwargs)

    table.update_item = racing_update
    ports = ScriptedPorts(list_rounds=[[], [_comment(777)]], post_id=100)
    assert _run(table, ports) == 777
    assert raced["done"]
    assert ports.created == []
    assert ports.updated == [(777, CONTENT)]
    assert table.items[PK]["comment_id"] == 777


def test_distinct_live_lease_still_blocks_after_dead_id_clear():
    """Clearing a dead id never grants the lease: a distinct owner's live
    lease still fails the creation condition on every round → contention,
    no POST, lease holder untouched."""
    table = FakeTable()
    _seed(table, owner=GUID_A, until=NOW + 100, comment=555)
    table.items[PK]["status"] = "ACTIVE"
    ports = ScriptedPorts(list_rounds=[[]], post_id=100)
    with pytest.raises(ReconcileError) as exc_info:
        _run(table, ports, owner=GUID_B)
    assert exc_info.value.error_class == "reconcile_contention"
    assert ports.created == []
    assert ports.updated == []
    assert table.items[PK]["claim_owner"] == GUID_A
    assert "comment_id" not in table.items[PK]


# --- issue 3: truncated listing (MAX_PAGES full) must fail closed ---


def _full_pages(count, *, start=10_000):
    """`count` full (PER_PAGE-entry) plain pages with distinct ids."""
    pages = []
    next_id = start
    for _ in range(count):
        pages.append([{"id": next_id + i, "body": "plain"} for i in range(PER_PAGE)])
        next_id += PER_PAGE
    return pages


def test_list_all_on_full_max_pages_returns_partial_without_raising():
    """`_list_all` (post-write re-check path) ignores completeness: on
    `MAX_PAGES` full pages it returns all listed comments, requests no extra
    page, and never raises `list_truncated`."""
    ports = ScriptedPorts(list_rounds=_full_pages(MAX_PAGES))
    comments = _list_all(ports.list_page)
    assert len(comments) == MAX_PAGES * PER_PAGE
    assert ports.list_calls == list(range(1, MAX_PAGES + 1))


def test_truncated_listing_with_live_marker_beyond_cap_fails_closed():
    """>1000 comments: MAX_PAGES full pages with the live canonical comment on
    the next page (stored comment_id 2041). The truncated listing must NOT be
    mistaken for proof of death: fail closed with `list_truncated`, never
    clear the stored id, never POST a second canonical comment, never retry
    the loop."""
    table = FakeTable()
    _seed(table, owner=GUID_A, until=NOW + 100, comment=2041)
    table.items[PK]["status"] = "ACTIVE"
    pages = _full_pages(MAX_PAGES)
    beyond_cap = [_comment(2041)]  # live canonical marker sits beyond MAX_PAGES
    ports = ScriptedPorts(list_rounds=[*pages, beyond_cap], post_id=9000)
    with pytest.raises(ReconcileError) as exc_info:
        _run(table, ports)
    assert exc_info.value.error_class == "list_truncated"
    assert table.updates == []  # no REMOVE / lease / persist
    assert ports.created == []  # no duplicate canonical POST
    assert ports.updated == []
    assert ports.deleted == []
    assert table.items[PK]["comment_id"] == 2041  # stored live id untouched
    assert ports.list_calls == list(range(1, MAX_PAGES + 1))  # stopped at cap


def test_truncated_listing_with_absent_record_never_posts():
    """Truncated listing with no stored record still fails closed: direct
    POST is forbidden when absence of a marker is unproven."""
    table = FakeTable()
    pages = _full_pages(MAX_PAGES)
    ports = ScriptedPorts(list_rounds=[*pages, [_comment(2041)]], post_id=9000)
    with pytest.raises(ReconcileError) as exc_info:
        _run(table, ports)
    assert exc_info.value.error_class == "list_truncated"
    assert table.updates == []
    assert ports.created == []
    assert ports.list_calls == list(range(1, MAX_PAGES + 1))
    assert PK not in table.items


def test_max_pages_full_with_dead_stored_id_fails_closed():
    """A full final page with no marker and a stored dead id means the
    listing is incomplete — clear+POST must not run (the marker could sit on
    the next page), fail closed instead."""
    table = FakeTable()
    _seed(table, owner=GUID_A, until=NOW - 5, comment=555)
    table.items[PK]["status"] = "ACTIVE"
    ports = ScriptedPorts(list_rounds=_full_pages(MAX_PAGES), post_id=100)
    with pytest.raises(ReconcileError) as exc_info:
        _run(table, ports)
    assert exc_info.value.error_class == "list_truncated"
    assert table.updates == []
    assert ports.created == []
    assert ports.updated == []
    assert table.items[PK]["comment_id"] == 555  # dead id not cleared
    assert ports.list_calls == list(range(1, MAX_PAGES + 1))


def test_truncated_listing_on_retry_round_fails_closed_before_clear_or_post():
    """Round 1 finds a marker whose PATCH 404s (`CommentNotFound` retry);
    round 2's listing is truncated with no marker → fail closed immediately
    with `list_truncated`, no dead-id clear, no POST, no contention loop."""
    table = FakeTable()
    _seed(table, owner=GUID_A, until=NOW + 100, comment=555)
    table.items[PK]["status"] = "ACTIVE"
    ports = ScriptedPorts(list_rounds=[[_comment(5)], *_full_pages(MAX_PAGES)], post_id=9000)
    ports.vanish_once(5)
    with pytest.raises(ReconcileError) as exc_info:
        _run(table, ports)
    assert exc_info.value.error_class == "list_truncated"
    assert table.updates == []
    assert ports.created == []
    assert ports.updated == []
    assert table.items[PK]["comment_id"] == 555  # stored id untouched
    assert ports.list_calls == [1, *range(1, MAX_PAGES + 1)]


def test_truncated_listing_with_marker_found_still_adopts():
    """A marker found within the first MAX_PAGES pages of a truncated
    listing is still adopted/PATCHed (only the no-marker case fails closed)."""
    table = FakeTable()
    _seed(table, owner=GUID_A, until=NOW + 100)
    pages = _full_pages(MAX_PAGES)
    pages[0][0] = _comment(5)  # marker on page 1
    ports = ScriptedPorts(list_rounds=pages)
    assert _run(table, ports) == 5
    assert ports.updated == [(5, CONTENT)]
    assert ports.created == []
    assert table.items[PK]["comment_id"] == 5
    assert ports.list_calls == list(range(1, MAX_PAGES + 1))


@pytest.mark.parametrize("final_page_size", [0, 1, PER_PAGE - 1])
def test_short_final_page_is_complete_and_dead_id_recovery_still_works(final_page_size):
    """Boundary: MAX_PAGES-1 full pages followed by a short final page ends
    the listing as COMPLETE. With no marker, dead-id clear + creation lease +
    POST recovery still work as before."""
    table = FakeTable()
    _seed(table, owner=GUID_A, until=NOW + 100, comment=555)
    table.items[PK]["status"] = "ACTIVE"
    final_page = [{"id": 50_000 + i, "body": "plain"} for i in range(final_page_size)]
    ports = ScriptedPorts(
        list_rounds=[
            *_full_pages(MAX_PAGES - 1),
            final_page,
            [_comment(100)],
        ],
        post_id=100,
    )
    assert _run(table, ports) == 100
    assert ports.created == [CONTENT]
    assert table.items[PK]["comment_id"] == 100
    assert _CLEAR_COMMENT_WITH_OWNER in table.updates
    assert ports.list_calls == [*range(1, MAX_PAGES + 1), 1]


# --- issue 1: post-write faults never mask a successful write ---


class _FaultyTable(FakeTable):
    """FakeTable that fails the persist update (finalize condition) once."""

    def update_item(self, **kwargs):
        if kwargs.get("ConditionExpression") == _FINALIZE_CONDITION:
            raise RuntimeError("ddb transport error on persist")
        return super().update_item(**kwargs)


def test_post_write_persist_failure_still_returns_posted_id(caplog):
    """POST succeeds, then the persist write fails (DDB transport) → the
    warning is logged and the posted id is returned, never raised."""
    table = _FaultyTable()
    _seed(table, owner=GUID_A, until=NOW - 5)
    ports = ScriptedPorts(list_rounds=[[], [_comment(100)]], post_id=100)
    with caplog.at_level(logging.WARNING, logger="common.reconcile"):
        assert _run(table, ports) == 100
    assert ports.created == [CONTENT]
    assert "comment_id" not in table.items[PK]  # persist did fail, yet no raise
    assert any(r.message == "reconcile_persist_failed" for r in caplog.records)


def test_post_write_recheck_list_fault_still_returns_posted_id(caplog):
    """POST succeeds, then the re-check GET fails (e.g. 429) → swallowed
    with a warning; the posted id is returned, no retry/notice overwrite."""
    table = FakeTable()
    _seed(table, owner=GUID_A, until=NOW - 5)
    ports = ScriptedPorts(list_rounds=[[]], post_id=100)
    calls = {"n": 0}

    def flaky_list(page):
        calls["n"] += 1
        if calls["n"] == 1:
            return []
        raise RuntimeError("recheck GET 429")

    ports.list_page = flaky_list
    with caplog.at_level(logging.WARNING, logger="common.reconcile"):
        assert _run(table, ports) == 100
    assert calls["n"] == 2
    assert ports.created == [CONTENT]
    assert any(r.message == "reconcile_post_write_recheck_failed" for r in caplog.records)


def test_adopt_cleanup_and_persist_failures_still_return_winner(caplog):
    """PATCH 5 succeeds, then duplicate DELETE and persist both fail → each
    is isolated/logged and the adopted winner 5 is still returned."""
    table = _FaultyTable()
    _seed(table, owner=GUID_A, until=NOW + 100)
    ports = ScriptedPorts(list_rounds=[[_comment(5), _comment(9)]])
    failing_delete = ports.delete_comment

    def flaky_delete(comment_id):
        failing_delete(comment_id)
        raise RuntimeError("DELETE 500")

    ports.delete_comment = flaky_delete
    with caplog.at_level(logging.WARNING, logger="common.reconcile"):
        assert _run(table, ports) == 5
    assert ports.updated == [(5, CONTENT)]
    assert ports.deleted == [9]
    assert ports.created == []
    messages = {r.message for r in caplog.records}
    assert {"reconcile_duplicate_delete_failed", "reconcile_persist_failed"} <= messages


def test_pre_write_create_failure_propagates():
    """The best-effort guard starts only AFTER the write: a POST failure
    (pre-write) still propagates for caller classification."""
    table = FakeTable()
    _seed(table, owner=GUID_A, until=NOW - 5)
    ports = ScriptedPorts(list_rounds=[[]], post_id=100)

    def failing_create(body):
        raise RuntimeError("POST 500")

    ports.create_comment = failing_create
    with pytest.raises(RuntimeError, match="POST 500"):
        _run(table, ports)
    assert "comment_id" not in table.items[PK]


def test_pre_write_patch_failure_propagates():
    """A non-404 PATCH failure is pre-write and propagates; only a vanished
    winner (CommentNotFound) is handled by the reconcile loop."""
    table = FakeTable()
    _seed(table, owner=GUID_A, until=NOW + 100)
    ports = ScriptedPorts(list_rounds=[[_comment(5)]])

    def failing_update(comment_id, body):
        raise RuntimeError("PATCH 500")

    ports.update_comment = failing_update
    with pytest.raises(RuntimeError, match="PATCH 500"):
        _run(table, ports)
    assert ports.created == []


def test_post_write_recheck_delete_failure_is_isolated_and_cleanup_continues(caplog):
    """POST succeeds; the re-check lists the posted comment plus two strays.
    The first stray's DELETE raises → warning logged, no exception escapes,
    the posted id is returned, and the second stray's DELETE still runs."""
    table = FakeTable()
    _seed(table, owner=GUID_A, until=NOW - 5)
    ports = ScriptedPorts(
        list_rounds=[[], [_comment(100), _comment(7), _comment(9)]],
        post_id=100,
    )
    attempted = []

    def flaky_delete(comment_id):
        attempted.append(comment_id)
        if comment_id == 7:
            raise RuntimeError("DELETE 500")

    ports.delete_comment = flaky_delete
    with caplog.at_level(logging.WARNING, logger="common.reconcile"):
        assert _run(table, ports) == 100
    assert ports.created == [CONTENT]
    assert attempted == [7, 9]  # cleanup continued past the failing first stray
    assert any(r.message == "reconcile_duplicate_delete_failed" for r in caplog.records)


class _RecordingTable:
    """Minimal table double recording update_item calls; get_item returns a
    fixed payload (possibly malformed) without applying anything."""

    def __init__(self, item):
        self._item = item
        self.updates = []

    def get_item(self, pk):
        return self._item

    def update_item(self, **kwargs):
        self.updates.append(kwargs)
        return {}


@pytest.mark.parametrize("bad_item", [[], "not-a-dict", ["record"], None])
def test_clear_dead_comment_id_non_dict_record_returns_false_no_update(bad_item):
    table = _RecordingTable(bad_item)
    assert _clear_dead_comment_id(table, PK) is False
    assert table.updates == []


@pytest.mark.parametrize(
    "item",
    [
        {"comment_id": 555, "generation": 2},  # missing head_sha
        {"comment_id": 555, "head_sha": 123, "generation": 2},  # non-str head_sha
        {"comment_id": 555, "head_sha": None, "generation": 2},  # absent-ish
    ],
)
def test_clear_dead_comment_id_bad_head_sha_returns_false_no_update(item):
    table = _RecordingTable(item)
    assert _clear_dead_comment_id(table, PK) is False
    assert table.updates == []


@pytest.mark.parametrize("bad_generation", ["2", True, None])
def test_clear_dead_comment_id_bad_generation_returns_false_no_update(bad_generation):
    table = _RecordingTable({"comment_id": 555, "head_sha": SHA_B, "generation": bad_generation})
    assert _clear_dead_comment_id(table, PK) is False
    assert table.updates == []


@pytest.mark.parametrize("bad_claim_owner", [None, 123, ["owner"]])
def test_clear_dead_comment_id_non_str_claim_owner_returns_false_no_update(bad_claim_owner):
    table = _RecordingTable(
        {
            "comment_id": 555,
            "head_sha": SHA_B,
            "generation": 2,
            "claim_owner": bad_claim_owner,
        }
    )
    assert _clear_dead_comment_id(table, PK) is False
    assert table.updates == []


@pytest.mark.parametrize("bad_comment_id", [True, 0])
def test_clear_dead_comment_id_non_positive_or_bool_returns_true_no_update(bad_comment_id):
    table = _RecordingTable(
        {
            "comment_id": bad_comment_id,
            "head_sha": SHA_B,
            "generation": 2,
            "claim_owner": GUID_A,
        }
    )
    assert _clear_dead_comment_id(table, PK) is True
    assert table.updates == []
