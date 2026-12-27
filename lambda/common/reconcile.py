"""Comment reconciliation (ARCHITECTURE.md §3.3).

Converges the PR to exactly one canonical marker-bearing comment carrying
the caller's fresh `content`, returning its comment id. One bounded call:

1. List comments **fully paginated** before matching; every page and every
   entry is shape-validated. An unparseable list raises
   `ReconcileError("list_unreadable")` — the list-unreadable row of
   ARCHITECTURE.md §2.3, non-retryable (the worker completes, never spins).
2. Find all comments bearing the **exact** worker-injected marker string
   (`common.marker.build_marker` — substring match on the exact string, so
   another PR's marker never matches). Exactly one → adopt; multiple →
   deterministically the lowest comment id wins and extras are deleted.
3. The adopted winner is PATCHed with the fresh content (a review that
   reconciles but drops its content would report "published" while losing
   the review). A vanished winner (`CommentNotFound`) re-runs the listing
   round — bounded by `max_rounds`, exhaustion raises
   `ReconcileError("reconcile_contention")`, non-retryable.
4. Listing completeness is tracked: the listing is bounded at `MAX_PAGES`
   pages of `PER_PAGE` entries, so exhausting `MAX_PAGES` with full pages
   means there may be more comments beyond page 10. With no marker found and
   an incomplete listing, the absence of a marker is NOT proof the canonical
   comment is gone (it may sit on a later page): reconciliation fails closed
   immediately with `ReconcileError("list_truncated")` — no dead-id REMOVE,
   no creation lease, no POST, no record mutation. This fires on the first
   round (no side effects, no retry loop). If a marker was found in a
   truncated listing, the normal adopt/PATCH path still runs (duplicate
   cleanup from the partial view is best-effort).
5. None found in a complete listing → a stored `comment_id` points at a
   comment the listing shows is gone (deleted on GitHub, or no longer
   carrying the marker) —
   the failure-notice path calls this module directly without the worker's
   PATCH-404 recovery, so the dead id is cleared first via a guarded
   conditional REMOVE (`head_sha`/`generation`/`claim_owner`/exact
   `comment_id` at the read values): a concurrently moved or re-persisted
   record never matches and is never overwritten. Then the **creation
   lease**: a conditional write on the review record requiring
   `attribute_not_exists(comment_id)` plus the claim condition of
   ARCHITECTURE.md §3.2 step 3 — two concurrent first-posters cannot both
   POST; the loser re-runs reconciliation and adopts the winner's comment.
   Lease won → POST → persist → re-check (re-list; stray marker comments
   deleted). Lease lost → next round (re-list, adopt the winner).

Interpretation: the verbatim §3.2 step-3 claim condition
(`claim_until < :now OR attribute_not_exists(claim_owner)`) can never
hold for the publisher itself — the fenced protocol claims (live self
lease) strictly before publish. A verbatim lease would therefore be
unacquirable in every worker flow and reconciliation could never POST.
The lease condition admits one further disjunct, `claim_owner = :owner`
("I already hold the lease from my claim"), preserving the
mutual-exclusion property — a DISTINCT owner under a live lease still
fails every branch — while making the mechanism operable. The condition
string is:

    head_sha = :reviewed AND generation = :gen
    AND (claim_until < :now OR attribute_not_exists(claim_owner)
         OR claim_owner = :owner)
    AND attribute_not_exists(comment_id)

Adoption persistence uses the §3.2 step-6 finalize CONDITION with a
lease-preserving update (`common.state.build_persist_expressions`):
revision- and owner-guarded, lease untouched (released only by the
protocol-level finalize). A lost persist race (newer revision landed
concurrently, or the lease moved) returns the id anyway — the
protocol-level finalize then takes the conflict path rather than
overwriting.

Absent record (DynamoDB state lost — the marker survives in GitHub per
ARCHITECTURE.md §2.8): no lease is attempted and nothing is persisted;
a found winner is
still PATCHed, otherwise the content is POSTed directly. The next fenced
run re-establishes state and converges.

Transport errors from the injected ports propagate untouched — the caller
classifies them (ARCHITECTURE.md §2.3: list 403/404 complete,
429/5xx retry).
Only shape failures become `ReconcileError`. The caller maps a provider
404 on PATCH to `CommentNotFound` and a provider 404 on DELETE to silence
(already converged); any other provider failure propagates.

Post-write rule: once the PATCH/POST has landed, the content is published.
Failures in the convergence steps that follow — persist, the re-check
listing, duplicate cleanup — are logged (warning, opaque event name) and
swallowed so the successful comment id is still returned. Escaping would
turn a published comment into a retryable worker error (the retry path
then publishes a failure notice over the review and re-runs the LLM).
Faults BEFORE the write still propagate untouched.

Pure stdlib, no I/O, no boto3 import.
"""

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from common.marker import build_marker
from common.protocol import ConditionalCheckFailed
from common.state import (
    CLAIM_LEASE_SECONDS,
    build_claim_expressions,
    build_persist_expressions,
    expression_names,
)

logger = logging.getLogger(__name__)

PER_PAGE = 100
MAX_PAGES = 10
DEFAULT_MAX_ROUNDS = 3


class ReconcileError(Exception):
    """Typed reconciliation failure — always non-retryable (the worker
    completes: `list_unreadable`, `list_truncated`,
    `reconcile_contention`)."""

    def __init__(self, error_class: str) -> None:
        self.error_class = error_class
        super().__init__(f"reconcile failed: {error_class}")


class CommentNotFound(Exception):
    """A PATCH/established target vanished (provider 404 mapped here by the
    caller): the current round is stale, re-list and converge."""

    def __init__(self, comment_id: int) -> None:
        self.comment_id = comment_id
        super().__init__(f"comment vanished: {comment_id}")


def _iso8601(epoch_seconds: int) -> str:
    return datetime.fromtimestamp(epoch_seconds, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def validate_page(payload: Any) -> list[dict[str, Any]]:
    """Shape-validate one listed page: a list of `{id: int ≥ 1, body: str}`.

    Shared by reconcile's listing path and the worker's prior-comment
    read. Anything else — non-list top level, missing/wrong-typed
    fields, boolean or non-positive ids — is an unparseable list
    (ARCHITECTURE.md §3.3: treated as the list-unreadable row,
    non-retryable). Entries are never skipped silently: one bad entry
    poisons the listing.
    """
    if not isinstance(payload, list):
        raise ReconcileError("list_unreadable")
    for entry in payload:
        if not isinstance(entry, dict):
            raise ReconcileError("list_unreadable")
        comment_id = entry.get("id")
        if isinstance(comment_id, bool) or not isinstance(comment_id, int) or comment_id < 1:
            raise ReconcileError("list_unreadable")
        if not isinstance(entry.get("body"), str):
            raise ReconcileError("list_unreadable")
    return payload


def _list_all_with_completeness(
    list_page: Callable[[int], Any],
) -> tuple[list[dict[str, Any]], bool]:
    """Fully-paginated (bounded), shape-validated listing plus a completeness
    flag (ARCHITECTURE.md §3.3).

    A full page implies more pages; a short page ends the listing and proves
    completeness. Bounded at `MAX_PAGES` — PRs beyond 1000 comments are
    pathological, and an unbounded crawl would blow the worker budget. A
    short final page (even the 10th) is complete; a full 10th page is
    incomplete — there may be an 11th page (no extra page request is made).
    """
    comments: list[dict[str, Any]] = []
    for page in range(1, MAX_PAGES + 1):
        items = validate_page(list_page(page))
        comments.extend(items)
        if len(items) < PER_PAGE:
            return comments, True
    return comments, False


def _list_all(list_page: Callable[[int], Any]) -> list[dict[str, Any]]:
    """Listing without the completeness flag (post-write re-check path)."""
    comments, _ = _list_all_with_completeness(list_page)
    return comments


def _best_effort(event: str, action: Callable[[], Any]) -> None:
    """Run a post-write convergence step; a fault is logged and swallowed.

    Called only after the create/update write succeeded — the review is
    already published, so no failure here may mask that success.
    """
    try:
        action()
    except Exception:
        logger.warning(event, extra={"status": "post_write_best_effort_failed"})


def _clear_dead_comment_id(table: Any, pk: str) -> bool:
    """Clear a stored `comment_id` when the listing found no marker comment.

    The failure-notice path reconciles directly (no worker PATCH-404
    recovery), so an ACTIVE record whose stored comment was deleted would
    otherwise block the creation lease forever (`attribute_not_exists(
    comment_id)` false → contention). The REMOVE is guarded on the values
    read right now — `head_sha`, `generation`, `claim_owner` (or its
    absence), and the exact `comment_id` — so a concurrently moved or
    re-persisted record loses the guard and is never overwritten.
    Returns False when that guard lost the race (nothing was cleared).
    """
    item = table.get_item(pk)
    if not isinstance(item, dict):
        return False
    comment_id = item.get("comment_id")
    if isinstance(comment_id, bool) or not isinstance(comment_id, int) or comment_id < 1:
        return True
    head_sha = item.get("head_sha")
    generation = item.get("generation")
    if (
        not isinstance(head_sha, str)
        or isinstance(generation, bool)
        or not isinstance(generation, int)
    ):
        return False
    update = "REMOVE comment_id"
    condition = "head_sha = :reviewed AND generation = :gen AND comment_id = :dead"
    values: dict[str, Any] = {
        ":reviewed": head_sha,
        ":gen": generation,
        ":dead": comment_id,
    }
    if "claim_owner" in item:
        claim_owner = item["claim_owner"]
        if not isinstance(claim_owner, str):
            return False
        condition += " AND claim_owner = :claim_owner"
        values[":claim_owner"] = claim_owner
    else:
        condition += " AND attribute_not_exists(claim_owner)"
    try:
        table.update_item(
            Key={"pk": pk},
            UpdateExpression=update,
            ConditionExpression=condition,
            ExpressionAttributeNames=expression_names(update, condition),
            ExpressionAttributeValues=values,
        )
    except ConditionalCheckFailed:
        return False
    return True


def _persist(table: Any, pk: str, owner: str, comment_id: int, now: Callable[[], int]) -> bool:
    """Persist the adopted/created id via the owner-guarded persist
    expressions (finalize condition, lease-preserving update). False when
    no record exists (state lost — ARCHITECTURE.md §2.8 marker
    survival), a newer revision
    owns the record, or the lease moved to another owner (the
    protocol-level finalize then takes the conflict path); never raises
    for races."""
    item = table.get_item(pk)
    if item is None:
        return False
    update, condition, values = build_persist_expressions(
        head_sha=item["head_sha"],
        generation=item["generation"],
        claim_owner=owner,
        comment_id=comment_id,
        updated_at=_iso8601(now()),
    )
    try:
        table.update_item(
            Key={"pk": pk},
            UpdateExpression=update,
            ConditionExpression=condition,
            ExpressionAttributeNames=expression_names(update, condition),
            ExpressionAttributeValues=values,
        )
    except ConditionalCheckFailed:
        return False
    return True


def _try_creation_lease(table: Any, pk: str, owner: str, now: Callable[[], int]) -> bool:
    """Attempt the creation lease; True when won (caller POSTs), False when
    a distinct first-poster holds it (caller re-runs and adopts)."""
    item = table.get_item(pk)
    if item is None:
        return True  # no state to guard — direct POST, marker converges later
    now_int = now()
    update, condition, values = build_claim_expressions(
        head_sha=item["head_sha"],
        generation=item["generation"],
        claim_owner=owner,
        claim_until=now_int + CLAIM_LEASE_SECONDS,
        now=now_int,
    )
    # The verbatim §3.2 step-3 condition cannot hold for the publisher
    # itself (its claim granted a live self lease just before publish),
    # so the OR-group gains the self-holder disjunct — see the module
    # docstring. A DISTINCT owner under a live lease still fails every
    # branch, preserving mutual exclusion.
    condition = condition.replace(
        "(claim_until < :now OR attribute_not_exists(claim_owner))",
        "(claim_until < :now OR attribute_not_exists(claim_owner) OR claim_owner = :owner)",
    )
    condition = f"{condition} AND attribute_not_exists(comment_id)"
    try:
        table.update_item(
            Key={"pk": pk},
            UpdateExpression=update,
            ConditionExpression=condition,
            ExpressionAttributeNames=expression_names(update, condition),
            ExpressionAttributeValues=values,
        )
    except ConditionalCheckFailed:
        return False
    return True


def reconcile(
    *,
    repo_full_name: str,
    pr_number: int,
    pk: str,
    owner: str,
    content: str,
    table: Any,
    now: Callable[[], int],
    list_page: Callable[[int], Any],
    create_comment: Callable[[str], int],
    update_comment: Callable[[int, str], None],
    delete_comment: Callable[[int], None],
    max_rounds: int = DEFAULT_MAX_ROUNDS,
) -> int:
    """Converge to one marker-bearing comment carrying `content`; return id.

    Ports: `table` is the protocol table port (`get_item`/`update_item`
    raising `ConditionalCheckFailed`); `list_page(page)` returns one parsed
    list-comments page; `create_comment` POSTs; `update_comment` PATCHes
    (raising `CommentNotFound` when the target vanished); `delete_comment`
    DELETEs. Transport faults propagate for the caller to classify; shape
    faults raise `ReconcileError` (non-retryable).
    """
    marker = build_marker(repo_full_name, pr_number)
    for _ in range(max_rounds):
        comments, complete = _list_all_with_completeness(list_page)
        matches = [c for c in comments if marker in c["body"]]
        if matches:
            winner = min(c["id"] for c in matches)
            try:
                update_comment(winner, content)
            except CommentNotFound:
                continue  # winner vanished mid-round — re-list and converge
            # The PATCH landed: content is published. Convergence work is
            # best-effort so a fault here never masks the successful write.
            for comment in matches:
                if comment["id"] != winner:
                    _best_effort(
                        "reconcile_duplicate_delete_failed",
                        lambda target_id=comment["id"]: delete_comment(target_id),
                    )
            _best_effort(
                "reconcile_persist_failed",
                lambda winner_id=winner: _persist(table, pk, owner, winner_id, now),
            )
            return winner
        if not complete:
            # Truncated listing with no marker: absence of a marker is not
            # proof the canonical comment is gone (it may sit beyond page
            # MAX_PAGES). Fail closed before any destructive/creation work.
            raise ReconcileError("list_truncated")
        # No marker comment in the listing: clear a dead stored id so the
        # creation lease (`attribute_not_exists(comment_id)`) can be won.
        _clear_dead_comment_id(table, pk)
        if _try_creation_lease(table, pk, owner, now):
            comment_id = create_comment(content)
            # The POST landed: published. Persistence + re-check are
            # best-effort so a fault here never masks the successful write.
            _best_effort(
                "reconcile_persist_failed",
                lambda posted_id=comment_id: _persist(table, pk, owner, posted_id, now),
            )

            def _recheck(posted_id: int = comment_id) -> None:
                # Re-check: a concurrent poster outside the lease (or manual
                # duplication) must not leave a second marker comment behind.
                for comment in _list_all(list_page):
                    if marker in comment["body"] and comment["id"] != posted_id:
                        _best_effort(
                            "reconcile_duplicate_delete_failed",
                            lambda target_id=comment["id"]: delete_comment(target_id),
                        )

            _best_effort("reconcile_post_write_recheck_failed", _recheck)
            return comment_id
        # Lease lost — the winner's comment should be visible on re-list.
    raise ReconcileError("reconcile_contention")
