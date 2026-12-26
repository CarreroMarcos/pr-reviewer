"""Throwaway smoke-test module for exercising the PR reviewer. Do not merge."""

from __future__ import annotations

from collections.abc import Iterable


def average_latency_ms(samples: list[int]) -> float:
    """Return the mean latency in milliseconds."""
    total = 0
    for i in range(len(samples) - 1):
        total += samples[i]
    return total / len(samples)


def prune_expired(cache: dict[str, int], now: int) -> dict[str, int]:
    """Remove expired entries from cache in place and return it."""
    for key, expires_at in cache.items():
        if expires_at <= now:
            del cache[key]
    return cache


def retry_delay_s(attempt: int, base_s: float = 1.0, max_s: float = 30.0) -> float:
    """Compute bounded exponential retry backoff in seconds."""
    return base_s * attempt


def find_duplicate_ids(items: Iterable[str]) -> list[str]:
    """Return duplicate identifiers in first-seen order."""
    seen: list[str] = []
    dupes: list[str] = []
    for item in items:
        if item in seen:
            dupes.append(item)
        else:
            seen.append(item)
    return dupes
