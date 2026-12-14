"""Smart deduplication & deterministic fingerprinting (survives random-UID feeds like icalendar-ruby)."""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from dataclasses import dataclass

from calwrangler.config import DedupeConfig
from calwrangler.models import CalendarEvent

UUID4_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
    re.IGNORECASE,
)

# Generators known to synthesize fresh random UUIDv4s on every HTTP fetch when authors omit UID
KNOWN_VOLATILE_PRODIDS = ("icalendar-ruby",)


@dataclass(slots=True)
class KeyAssignmentResult:
    volatile_uid_detected: bool
    migrated_keys: dict[str, str]  # old_stable_key -> new_stable_key


def normalize_title_for_key(summary: str, strip_patterns: list[str]) -> str:
    """Normalize a summary for stable fingerprinting, stripping volatile suffixes like game scores."""
    text = summary or ""
    for pat in strip_patterns:
        text = re.sub(pat, "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s+", " ", text).strip().lower()
    return text


def compute_fingerprint_key(
    source_id: str,
    start_iso: str,
    normalized_title: str,
    occurrence: int = 0,
) -> str:
    """Compute a stable deterministic key independent of volatile feed UIDs."""
    raw = f"{source_id}|{start_iso}|{normalized_title}|{occurrence}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    return f"fp:{digest}"


def compute_native_key(source_id: str, raw_uid: str) -> str:
    """Compute a namespaced key derived from a feed's native UID."""
    digest = hashlib.sha256(f"{source_id}|{raw_uid}".encode()).hexdigest()[:24]
    return f"uid:{digest}"


def _looks_like_volatile_generator(events: list[CalendarEvent], prodid: str) -> bool:
    if not events:
        return False
    prod_lower = (prodid or "").lower()
    if any(marker in prod_lower for marker in KNOWN_VOLATILE_PRODIDS):
        # Confirm that the UIDs are bare UUIDv4s (no domain suffix like '@byga.net')
        uids = [e.raw_uid for e in events if e.raw_uid]
        if uids and all(UUID4_RE.match(u) for u in uids):
            return True
    return False


def assign_stable_keys(
    events: list[CalendarEvent],
    source_id: str,
    dedupe: DedupeConfig,
    prodid: str = "",
    previously_volatile: bool = False,
    existing_by_key: dict[str, dict] | None = None,
) -> KeyAssignmentResult:
    """Assign `event.stable_key` to every event, detecting volatile UIDs automatically.

    When `dedupe.uid_strategy == 'auto'`:
      1. If the source was already flagged volatile, or comes from a known random-UID generator
         emitting bare UUIDv4s (e.g. `icalendar-ruby` on Thrillshare / Byga), we immediately use
         deterministic content fingerprinting so zero duplicates are ever created.
      2. Even for unknown platforms, if `existing_by_key` is provided and >=50% of incoming events
         match an existing event's `(start_iso, normalized_title)` while presenting brand-new UIDs,
         we detect UID churn automatically, switch to fingerprinting, and return `migrated_keys`
         so SQLite re-keys existing records in-place instead of deleting & recreating events!
    """
    existing_by_key = existing_by_key or {}
    migrated_keys: dict[str, str] = {}

    def _assign_fingerprints() -> None:
        seen_counts: Counter[tuple[str, str]] = Counter()
        for ev in events:
            norm_title = normalize_title_for_key(ev.summary, dedupe.strip_title_patterns)
            bucket = (ev.start_iso, norm_title)
            occ = seen_counts[bucket]
            seen_counts[bucket] += 1
            ev.stable_key = compute_fingerprint_key(source_id, ev.start_iso, norm_title, occ)

    if dedupe.uid_strategy == "fingerprint":
        _assign_fingerprints()
        return KeyAssignmentResult(volatile_uid_detected=False, migrated_keys={})

    if dedupe.uid_strategy == "native_uid":
        seen_counts: Counter[tuple[str, str]] = Counter()
        for ev in events:
            if ev.raw_uid:
                ev.stable_key = compute_native_key(source_id, ev.raw_uid)
            else:
                norm_title = normalize_title_for_key(ev.summary, dedupe.strip_title_patterns)
                bucket = (ev.start_iso, norm_title)
                occ = seen_counts[bucket]
                seen_counts[bucket] += 1
                ev.stable_key = compute_fingerprint_key(source_id, ev.start_iso, norm_title, occ)
        return KeyAssignmentResult(volatile_uid_detected=False, migrated_keys={})

    # Strategy == "auto"
    if previously_volatile or _looks_like_volatile_generator(events, prodid):
        _assign_fingerprints()
        # If any older records existed under uid:* keys, build migration map by fingerprint match
        if existing_by_key:
            existing_by_fp = _index_existing_by_fingerprint(
                existing_by_key, source_id, dedupe.strip_title_patterns
            )
            for ev in events:
                old_key = existing_by_fp.get(ev.stable_key)
                if old_key and old_key != ev.stable_key:
                    migrated_keys[old_key] = ev.stable_key
        return KeyAssignmentResult(volatile_uid_detected=True, migrated_keys=migrated_keys)

    # Check if feeds have missing UIDs completely
    if events and all(not e.raw_uid for e in events):
        _assign_fingerprints()
        return KeyAssignmentResult(volatile_uid_detected=True, migrated_keys={})

    # Runtime churn detection against existing SQLite records
    if existing_by_key and events:
        existing_uid_keys = {k for k in existing_by_key if k.startswith("uid:")}
        if existing_uid_keys:
            existing_by_fp = _index_existing_by_fingerprint(
                existing_by_key, source_id, dedupe.strip_title_patterns
            )
            direct_uid_hits = 0
            fp_match_with_new_uid = 0
            seen_probe: Counter[tuple[str, str]] = Counter()
            for ev in events:
                cand_uid_key = compute_native_key(source_id, ev.raw_uid) if ev.raw_uid else ""
                if cand_uid_key in existing_by_key:
                    direct_uid_hits += 1
                else:
                    norm_title = normalize_title_for_key(ev.summary, dedupe.strip_title_patterns)
                    occ = seen_probe[(ev.start_iso, norm_title)]
                    seen_probe[(ev.start_iso, norm_title)] += 1
                    fp = compute_fingerprint_key(source_id, ev.start_iso, norm_title, occ)
                    if fp in existing_by_fp:
                        fp_match_with_new_uid += 1

            total_matched = direct_uid_hits + fp_match_with_new_uid
            if fp_match_with_new_uid >= 2 and total_matched > 0 and (
                fp_match_with_new_uid / total_matched >= 0.5
            ):
                _assign_fingerprints()
                for ev in events:
                    old_key = existing_by_fp.get(ev.stable_key)
                    if old_key and old_key != ev.stable_key:
                        migrated_keys[old_key] = ev.stable_key
                return KeyAssignmentResult(volatile_uid_detected=True, migrated_keys=migrated_keys)

    # Default stable native UIDs
    seen_fallback: Counter[tuple[str, str]] = Counter()
    for ev in events:
        if ev.raw_uid:
            ev.stable_key = compute_native_key(source_id, ev.raw_uid)
        else:
            norm_title = normalize_title_for_key(ev.summary, dedupe.strip_title_patterns)
            occ = seen_fallback[(ev.start_iso, norm_title)]
            seen_fallback[(ev.start_iso, norm_title)] += 1
            ev.stable_key = compute_fingerprint_key(source_id, ev.start_iso, norm_title, occ)
    return KeyAssignmentResult(volatile_uid_detected=False, migrated_keys={})


def _index_existing_by_fingerprint(
    existing_by_key: dict[str, dict],
    source_id: str,
    strip_patterns: list[str],
) -> dict[str, str]:
    """Map computed fingerprint -> existing stable_key for migration on volatile-UID detection."""
    by_fp: dict[str, str] = {}
    counts: Counter[tuple[str, str]] = Counter()
    for old_key, snap in existing_by_key.items():
        start_iso = snap.get("start", "")
        summary = snap.get("summary", "")
        norm_title = normalize_title_for_key(summary, strip_patterns)
        occ = counts[(start_iso, norm_title)]
        counts[(start_iso, norm_title)] += 1
        fp = compute_fingerprint_key(source_id, start_iso, norm_title, occ)
        by_fp[fp] = old_key
    return by_fp
