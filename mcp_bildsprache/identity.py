"""Identity pack loader and resolver for brand-scoped reference images.

Identity packs live on the `identity-data` Docker volume, mounted read-only
at `/data/identity/<brand-dir>/`. Each brand has its own `manifest.json`
declaring reference-image slots and resolution rules (see
`docs/identity/README.md`).

Nothing in this module reaches the network or touches the filesystem outside
of the configured root. `resolve_identity` is a pure function of (pack,
prompt) and is safe to call per-request.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError

from mcp_bildsprache.slugs import BRAND_PREFIXES
from mcp_bildsprache.types import IdentityPack, IdentitySlot

logger = logging.getLogger(__name__)


# Markers that indicate a prompt is NOT about a person/scene. When any of
# these substrings appear (case-insensitive) in the prompt, identity
# resolution returns an empty list — no references, no composition clause.
PERSON_EXCLUDING_MARKERS: tuple[str, ...] = (
    "icon",
    "flat illustration",
    "abstract pattern",
    "logo",
    "architectural detail",
    "svg",
)

# `include_people=None` heuristic. A negation wins over a person word ("No
# people" contains "people"); neither → the manifest rules decide.
# ponytail: substring/word lists, not NLP; extend the lists when a prompt misfires.
NO_PEOPLE_MARKERS: tuple[str, ...] = (
    "no people",
    "no person",
    "nobody",
    "empty room",
    "still life",
    "without people",
    "keine personen",
    "ohne menschen",
)
_PERSON_WORDS = re.compile(
    r"\b(casey|man|men|woman|person|people|portrait|selfie|he|him|his|himself)\b",
    re.IGNORECASE,
)


def people_hint(prompt: str) -> tuple[bool | None, str]:
    """(want person refs?, why) from the prompt text; None = no signal."""
    lowered = prompt.lower()
    if any(m in lowered for m in NO_PEOPLE_MARKERS):
        return False, "prompt excludes people"
    if _PERSON_WORDS.search(prompt):
        return True, "prompt names a person"
    return None, "manifest rules"


class _SlotSchema(BaseModel):
    files: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)


class _RulesSchema(BaseModel):
    always_include: list[str] = Field(default_factory=list)
    include_if_prompt_matches: dict[str, list[str]] = Field(default_factory=dict)
    exclude_if_prompt_matches: dict[str, list[str]] = Field(default_factory=dict)


class _ManifestSchema(BaseModel):
    version: int = 1
    slots: dict[str, _SlotSchema] = Field(default_factory=dict)
    rules: _RulesSchema = Field(default_factory=_RulesSchema)


def _brand_context_for_dir(dir_name: str) -> str:
    """Map a directory name (e.g. "casey-berlin") back to a brand context
    string (e.g. "@casey.berlin"). Falls through to "@<dir_name>" if the
    directory does not appear in BRAND_PREFIXES.
    """
    for ctx, prefix in BRAND_PREFIXES.items():
        if prefix == dir_name:
            # BRAND_PREFIXES keys are like "casey.berlin" / "cdit-works.de"
            # — prepend @ for the canonical brand context string.
            return f"@{ctx}"
    return f"@{dir_name}"


def _load_one_pack(brand_dir: Path) -> IdentityPack | None:
    """Load a single brand's manifest + validate referenced files.

    Emits WARN logs for missing/malformed manifests and missing files;
    returns None for unrecoverable cases (missing or unparseable manifest).
    """
    manifest_path = brand_dir / "manifest.json"
    brand_ctx = _brand_context_for_dir(brand_dir.name)

    if not manifest_path.is_file():
        logger.warning(
            "identity_manifest_missing path=%s brand=%s",
            manifest_path,
            brand_ctx,
        )
        return None

    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        logger.warning(
            "identity_manifest_unparseable path=%s error=%s",
            manifest_path,
            exc,
        )
        return None

    try:
        parsed = _ManifestSchema.model_validate(raw)
    except ValidationError as exc:
        logger.warning(
            "identity_manifest_invalid path=%s error=%s",
            manifest_path,
            exc,
        )
        return None

    # Preserve manifest declaration order for slots.
    slots: list[IdentitySlot] = []
    for slot_name, slot_data in parsed.slots.items():
        resolved_files: list[Path] = []
        unavailable = False
        for file_name in slot_data.files:
            file_path = brand_dir / file_name
            if not file_path.is_file():
                logger.warning(
                    "identity_file_missing brand=%s slot=%s path=%s",
                    brand_ctx,
                    slot_name,
                    file_path,
                )
                unavailable = True
                continue
            resolved_files.append(file_path)

        # A slot with no available files is marked unavailable — resolver
        # will silently skip it.
        if not resolved_files:
            unavailable = True

        slots.append(
            IdentitySlot(
                name=slot_name,
                files=tuple(resolved_files),
                tags=tuple(slot_data.tags),
                unavailable=unavailable,
            )
        )

    pack = IdentityPack(
        brand=brand_ctx,
        slots=tuple(slots),
        always_include=tuple(parsed.rules.always_include),
        include_if_prompt_matches={
            k: tuple(v) for k, v in parsed.rules.include_if_prompt_matches.items()
        },
        exclude_if_prompt_matches={
            k: tuple(v) for k, v in parsed.rules.exclude_if_prompt_matches.items()
        },
    )

    logger.info(
        "identity_pack_loaded=True brand=%s slots=%s",
        brand_ctx,
        [s.name for s in slots if not s.unavailable],
    )
    return pack


def load_identity_packs(root: Path) -> dict[str, IdentityPack]:
    """Scan ``root`` for per-brand identity manifests and return a mapping
    from brand context (e.g. ``"@casey.berlin"``) to the loaded pack.

    Missing root directory → empty mapping, no log (this is the
    "identity feature not configured" case). Missing/malformed per-brand
    manifests → WARN per issue, pack omitted from the result. Missing
    referenced image files → WARN per file, slot marked unavailable but
    pack still returned.
    """
    if not root.is_dir():
        return {}

    packs: dict[str, IdentityPack] = {}
    # Sorted for deterministic startup logs / test ordering.
    for child in sorted(root.iterdir()):
        if not child.is_dir():
            continue
        pack = _load_one_pack(child)
        if pack is not None:
            packs[pack.brand] = pack
    return packs


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------


def _prompt_has_person_excluding_marker(prompt: str) -> bool:
    """Return True when the prompt contains any person-excluding marker."""
    lowered = prompt.lower()
    return any(marker in lowered for marker in PERSON_EXCLUDING_MARKERS)


def _keyword_matches(prompt: str, keywords: tuple[str, ...]) -> bool:
    """Case-insensitive substring OR-match."""
    lowered = prompt.lower()
    return any(kw.lower() in lowered for kw in keywords)


def resolve_identity(pack: IdentityPack, prompt: str) -> list[Path]:
    """Return the ordered list of reference-image paths for ``prompt``.

    Pure function: same (pack, prompt) always returns the same list in the
    same order (manifest declaration order for slots, file order within).

    Rules, in order:
    1. If the prompt contains a person-excluding marker, return [].
    2. Every slot in ``always_include`` is attached (if available).
    3. Slots with an ``include_if_prompt_matches`` entry are attached when
       a keyword matches AND no keyword in their ``exclude_if_prompt_matches``
       entry matches.
    4. Unavailable slots (missing files) are silently skipped.
    """
    if _prompt_has_person_excluding_marker(prompt):
        return []

    selected: list[Path] = []
    for slot in pack.slots:
        if slot.unavailable:
            continue

        # Exclude rule takes priority over everything — if it matches, skip.
        exclude_kws = pack.exclude_if_prompt_matches.get(slot.name, ())
        if exclude_kws and _keyword_matches(prompt, exclude_kws):
            continue

        included = False
        if slot.name in pack.always_include:
            included = True
        else:
            include_kws = pack.include_if_prompt_matches.get(slot.name, ())
            if include_kws and _keyword_matches(prompt, include_kws):
                included = True

        if included:
            selected.extend(slot.files)

    return selected


def resolve_identity_for_call(
    pack: IdentityPack,
    prompt: str,
    include_dogs: bool | None = None,
    include_people: bool | None = None,
) -> list[Path]:
    """Wrapper around :func:`resolve_identity` that honours the overrides.

    Dog slots (tagged ``dog`` in the manifest) follow ``include_dogs``; every other slot
    is a person slot and follows ``include_people``, which falls back to
    :func:`people_hint` when None. Per override: ``None`` → manifest rules,
    ``True`` → force the slots in, ``False`` → drop them. Person-excluding
    markers ("icon", "logo", ...) drop every slot left on ``None`` and the
    prompt-word hint, but an explicit ``True`` wins: "no logos" with
    ``include_dogs=True`` still sends the dogs (COS-470).
    """
    base = resolve_identity(pack, prompt)  # [] when a marker is present
    if include_people is None and not _prompt_has_person_excluding_marker(prompt):
        include_people = people_hint(prompt)[0]
    if include_dogs is None and include_people is None:
        return base

    base_set = set(base)
    result: list[Path] = []
    for slot in pack.slots:
        if slot.unavailable:
            continue
        override = include_dogs if slot.is_dog else include_people
        keep = any(p in base_set for p in slot.files) if override is None else override
        if keep:
            result.extend(slot.files)
    return result


# ---------------------------------------------------------------------------
# Module-level cache (populated at startup)
# ---------------------------------------------------------------------------


_PACKS: dict[str, IdentityPack] = {}


def set_loaded_packs(packs: dict[str, IdentityPack]) -> None:
    """Replace the module-level identity-pack cache. Called from ``server.py``
    at startup once configuration is resolved.
    """
    global _PACKS
    _PACKS = dict(packs)


def get_loaded_packs() -> dict[str, IdentityPack]:
    """Return the currently-loaded identity packs (may be empty)."""
    return _PACKS


def get_pack_for_context(context: str | None) -> IdentityPack | None:
    """Look up an identity pack for a brand context.

    Active brand keys (May 2026 collapse): ``casey``, ``yorizon``. Legacy
    keys (``casey-berlin``, ``cdit-works``, ``casey.berlin``,
    ``@casey.berlin``, etc.) all resolve to the ``casey`` pack — the
    identity pack is unified across the former two surfaces.

    Tries the input as-is first, then a few normalisation passes against
    the loader's actual pack keys. Returns ``None`` when no variant matches.
    """
    if not context:
        return None

    # Direct hit (covers any key the loader actually produced).
    pack = _PACKS.get(context)
    if pack is not None:
        return pack

    # Map the input to the unified ``casey`` key when applicable. Tries
    # active and legacy pack-key forms in priority order — covers both
    # pre-rename (``@casey-berlin``) and post-rename (``@casey``) production
    # states.
    cleaned = context.strip().lstrip("@").lower()
    if cleaned in _CASEY_ALIASES:
        for candidate in (
            "casey",
            "@casey",
            "@casey.berlin",
            "casey-berlin",
            "@casey-berlin",
        ):
            pack = _PACKS.get(candidate)
            if pack is not None:
                return pack

    # Yorizon stays separate.
    if cleaned in {"yorizon", "@yorizon"}:
        for candidate in ("yorizon", "@yorizon"):
            pack = _PACKS.get(candidate)
            if pack is not None:
                return pack

    # Last resort: brand-normaliser fallback for anything unhandled above.
    from mcp_bildsprache.brands import normalize_brand

    canonical = normalize_brand(context)
    if canonical:
        for candidate in (canonical, f"@{canonical}", _legacy_form(canonical)):
            if candidate is None:
                continue
            pack = _PACKS.get(candidate)
            if pack is not None:
                return pack
    return None


# Brand-context strings that all resolve to the unified ``casey`` identity
# pack post-collapse.
_CASEY_ALIASES: frozenset[str] = frozenset({
    "casey",
    "casey-berlin",
    "casey.berlin",
    "casey_berlin",
    "cdit",
    "cdit-works",
    "cdit-works.de",
    "cdit_works",
    "cdit.works",
    "storykeep",
    "nah",
})


def _legacy_form(canonical: str) -> str | None:
    """Map a canonical bare slug to a legacy ``@``-prefixed pack key.

    Returns ``None`` for unknown canonicals. Used as a last-resort lookup
    against pack keys that may have been written under historical
    conventions.
    """
    return {
        "casey": "@casey",
        "casey-berlin": "@casey.berlin",
        "yorizon": "@yorizon",
    }.get(canonical)


def spread_across_slots(pack: IdentityPack, paths: list[Path], limit: int) -> list[Path]:
    """Keep at most ``limit`` of ``paths``, taking one file per slot in turn.

    Gemini caps "character" images per call (Nano Banana 2.1 takes 4, Pro 5).
    Truncating the manifest-ordered list would keep only Casey's shots and drop
    the dogs, so this deals round-robin across slots in manifest order:
    casey-1, sien-1, fimme-1, casey-2, ...
    """
    path_set = set(paths)
    per_slot = [[f for f in slot.files if f in path_set] for slot in pack.slots]
    picked: list[Path] = []
    depth = 0
    while len(picked) < limit and any(len(files) > depth for files in per_slot):
        for files in per_slot:
            if depth < len(files) and len(picked) < limit:
                picked.append(files[depth])
        depth += 1
    return picked
