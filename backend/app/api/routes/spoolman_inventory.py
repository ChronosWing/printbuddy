"""Spoolman inventory proxy endpoints.

Translates between Spoolman's data model and Printbuddy's internal
InventorySpool format so the frontend can use a single unified inventory UI
regardless of whether data comes from the local database or Spoolman.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from contextlib import AsyncExitStack, asynccontextmanager

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Query, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import delete, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.app.api.routes._spoolman_helpers import (
    NormalizedFilament,
    NormalizedVendorRef,
    _map_spoolman_spool,
    _safe_float,
    _safe_int,
    _safe_optional_float,
    assert_safe_spoolman_url,
)
from backend.app.core.auth import RequirePermissionIfAuthEnabled
from backend.app.core.database import get_db
from backend.app.core.permissions import Permission
from backend.app.models.ams_label import AmsLabel
from backend.app.models.printer import Printer
from backend.app.models.settings import Settings
from backend.app.models.spoolman_k_profile import SpoolmanKProfile
from backend.app.models.spoolman_location import SpoolmanNativeSlot
from backend.app.models.spoolman_slot_assignment import SpoolmanSlotAssignment
from backend.app.models.user import User
from backend.app.schemas.spool import SpoolKProfileBase
from backend.app.schemas.spoolman import SpoolmanFilamentPatch, SpoolmanSlotAssignmentEnriched
from backend.app.services.bambu_mqtt import BambuMQTTClient
from backend.app.services.completion_guard import FINALIZING_MESSAGE, completion_guard, guard_binding_write
from backend.app.services.printer_manager import printer_manager, read_all_printer_statuses, read_printer_status
from backend.app.services.spoolman import (
    SpoolmanClient,
    SpoolmanClientError,
    SpoolmanNotFoundError,
    SpoolmanUnavailableError,
    get_spoolman_client,
    init_spoolman_client,
)
from backend.app.services.spoolman_location_sync import (
    mirror_verified_native_return,
    native_return_guard,
    reconcile_spool_locations,
)
from backend.app.services.spoolman_tracking import get_fallback_spool_tag_for_slot
from backend.app.utils.filament_ids import (
    MATERIAL_TEMPS,
    effective_bambu_material,
    generic_bambu_filament_id,
    normalize_slicer_filament,
)

logger = logging.getLogger(__name__)

SPOOLMAN_EXTERNAL_AMS_ID = 255
SPOOLMAN_LOADED_SPOOL_TRAY_ID = 0
SPOOLMAN_DUAL_EXTERNAL_TRAY_IDS = {0, 1}

router = APIRouter(prefix="/spoolman/inventory", tags=["spoolman-inventory"])

# Shared by assignment and return writes. Acquire spool, printer, then slot.
_confirmed_slot_locks: dict[tuple[int, int, int], asyncio.Lock] = {}
_confirmed_spool_locks: dict[int, asyncio.Lock] = {}
_confirmed_printer_locks: dict[int, asyncio.Lock] = {}


@asynccontextmanager
async def _binding_write_lock(spool_id: int, printer_id: int, ams_id: int, tray_id: int):
    spool_lock = _confirmed_spool_locks.setdefault(spool_id, asyncio.Lock())
    printer_lock = _confirmed_printer_locks.setdefault(printer_id, asyncio.Lock())
    slot_lock = _confirmed_slot_locks.setdefault((printer_id, ams_id, tray_id), asyncio.Lock())
    async with spool_lock, printer_lock, slot_lock:
        yield


# Cache the last successful health-check timestamp to avoid a round-trip on
# every request.  A failed check clears the cache immediately.
_health_check_cache: dict[str, float] = {}
_HEALTH_CHECK_TTL = 30.0  # seconds


def _tag_cleared(val: str | None) -> bool:
    """Return True when a PATCH field explicitly removes a tag (null)."""
    return val is None


async def _clear_stale_tag_links(
    client: SpoolmanClient,
    *,
    tag: str,
    keep_spool_id: int,
    log_context: str,
) -> int:
    """Clear extra.tag on OTHER spools still claiming the given tag (#1457).

    A given AMS slot tag — whether a real RFID (tray_uuid/tag_uid) or the
    deterministic fallback derived from (printer_serial, ams_id, tray_id) for
    non-RFID slots — uniquely identifies one physical slot. When a spool is
    (re)bound to that slot via Assign or Link, any other Spoolman spool whose
    extra.tag still holds the same value is stale and would resurface in the
    hover card / fill-level lookup.

    Best-effort: per-spool patch failures are logged and skipped, never raised.
    Returns the number of spools cleared.
    """
    if not tag:
        return 0
    tag_upper = tag.upper()

    try:
        spools = await client.get_spools()
    except (SpoolmanClientError, SpoolmanUnavailableError) as exc:
        logger.warning("Could not enumerate spools for stale-tag cleanup: %s", exc)
        return 0

    cleared = 0
    for spool in spools:
        spool_id = spool.get("id")
        if not spool_id or spool_id == keep_spool_id:
            continue
        extra = spool.get("extra") or {}
        raw_tag = extra.get("tag", "")
        if not raw_tag:
            continue
        clean_tag = raw_tag.strip('"').upper()
        if clean_tag != tag_upper:
            continue
        try:
            await client.merge_spool_extra(spool_id, {"tag": json.dumps("")})
            cleared += 1
            logger.info(
                "Cleared stale tag '%s' from Spoolman spool %s (%s; reassigned to spool %s)",
                tag_upper[:16],
                spool_id,
                log_context,
                keep_spool_id,
            )
        except (SpoolmanClientError, SpoolmanUnavailableError, SpoolmanNotFoundError) as exc:
            logger.warning(
                "Failed to clear stale tag on Spoolman spool %s: %s",
                spool_id,
                exc,
            )
    return cleared


async def _clear_stale_slot_fallback_tag_links(
    client: SpoolmanClient,
    *,
    printer_serial: str,
    ams_id: int,
    tray_id: int,
    keep_spool_id: int,
) -> int:
    """Convenience wrapper: compute the slot's fallback tag and clear it from
    other spools. Used by the assign route, which identifies the slot by
    (printer, ams, tray) rather than by an explicit tag value.
    """
    fallback_tag = get_fallback_spool_tag_for_slot(printer_serial, ams_id, tray_id)
    if not fallback_tag:
        return 0
    return await _clear_stale_tag_links(
        client,
        tag=fallback_tag,
        keep_spool_id=keep_spool_id,
        log_context=f"printer={printer_serial} ams={ams_id} tray={tray_id}",
    )


async def _get_client(db: AsyncSession) -> SpoolmanClient:
    """Return a validated Spoolman client (URL checked, health-checked) or raise an HTTP error."""
    result = await db.execute(select(Settings))
    settings: dict[str, str] = {s.key: s.value for s in result.scalars().all()}

    enabled = settings.get("spoolman_enabled", "false").lower() == "true"
    url = settings.get("spoolman_url", "").strip()

    if not enabled:
        raise HTTPException(status_code=400, detail="Spoolman integration is not enabled")
    if not url:
        raise HTTPException(status_code=400, detail="Spoolman URL is not configured")

    # SSRF guard: reject dangerous schemes, cloud-metadata IPs (169.254.169.254, 100.100.100.200,
    # fd00:ec2::254), multicast and unspecified addresses — loopback and RFC-1918 ranges are
    # intentionally permitted (Spoolman commonly runs on the same host or home LAN).
    # Raises ValueError with a descriptive message on any violation.
    try:
        assert_safe_spoolman_url(url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # Re-use the cached client when URL is unchanged; reinitialise on URL change (cache invalidation).
    client = await get_spoolman_client()
    if not client or client.base_url != url.rstrip("/"):
        try:
            client = await init_spoolman_client(url)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # Only call health_check() when the cached result has expired.
    # Evict stale entries when URL changes (only one Spoolman URL is active at a time).
    if url not in _health_check_cache and _health_check_cache:
        _health_check_cache.clear()
    now = time.monotonic()
    last_ok = _health_check_cache.get(url, 0.0)
    if now - last_ok > _HEALTH_CHECK_TTL:
        if not await client.health_check():
            _health_check_cache.pop(url, None)
            raise HTTPException(status_code=503, detail="Spoolman server is not reachable")
        _health_check_cache[url] = now

    return client


@asynccontextmanager
async def _translate_spoolman_errors():
    """Translate Spoolman typed exceptions to HTTP errors for all inventory endpoints."""
    try:
        yield
    except SpoolmanNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Spool not found in Spoolman") from exc
    except SpoolmanClientError as exc:
        raise HTTPException(
            status_code=502,
            detail={
                "message": "Spoolman rejected the request",
                "upstream_status": exc.status_code,
                "upstream_body": getattr(exc, "response_text", ""),
            },
        ) from exc
    except SpoolmanUnavailableError as exc:
        raise HTTPException(status_code=503, detail="Spoolman server is not reachable") from exc


def _raise_if_partial_failure(spools: list[dict], results: list, operation: str) -> None:
    """Raise HTTP 502 if any gather result is an exception, logging each failure."""
    failures = [(s["id"], r) for s, r in zip(spools, results, strict=True) if isinstance(r, BaseException)]
    if failures:
        logger.error(
            "Partial %s failure: %d/%d spools failed: %s",
            operation,
            len(failures),
            len(spools),
            [(sid, type(exc).__name__) for sid, exc in failures],
        )
        raise HTTPException(
            status_code=502,
            detail=f"{operation} partially applied: {len(spools) - len(failures)}/{len(spools)} spools updated",
        )


async def _apply_price_if_set(client: SpoolmanClient, spool: dict, cost_per_kg: float | None) -> tuple[dict, list[str]]:
    """Patch the spool price; return (updated_spool, warnings).

    Returns the original spool and a non-empty warnings list when the price
    update fails, so the caller can return HTTP 207 instead of silently
    discarding the price.
    """
    if cost_per_kg is None:
        return spool, []
    try:
        async with _translate_spoolman_errors():
            updated = await client.update_spool_full(spool["id"], price=cost_per_kg)
        return updated, []
    except HTTPException as exc:
        if exc.status_code >= 500:
            raise  # Propagate network/server errors — don't swallow Spoolman outages
        logger.warning(
            "Price update failed for spool %d; spool created without price (cost_per_kg=%s, status=%d)",
            spool["id"],
            cost_per_kg,
            exc.status_code,
        )
        return spool, [f"price_not_set: Spoolman rejected the price update (HTTP {exc.status_code})"]


# ---------------------------------------------------------------------------
# Request / response schemas
# ---------------------------------------------------------------------------


_HEX_RE = re.compile(r"^[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?$")


def _validate_rgba(v: str | None) -> str | None:
    if v is None:
        return v
    clean = v.removeprefix("#")
    if not _HEX_RE.match(clean):
        raise ValueError("rgba must be a 6 or 8 character hex string (RRGGBB or RRGGBBAA)")
    return clean.upper()


def _validate_storage_location(v: str | None) -> str | None:
    if v is not None and any(c in v for c in ("\r", "\n", "\x00")):
        raise ValueError("storage_location must not contain control characters")
    return v


class SpoolmanInventoryCreate(BaseModel):
    # When spoolman_filament_id is provided the caller has already chosen a filament from the
    # Spoolman catalog, so material (and other metadata) are optional — the backend skips
    # find_or_create_filament() and uses the supplied ID directly.
    spoolman_filament_id: int | None = Field(None, gt=0)
    material: str | None = Field(None, min_length=1, max_length=64)
    subtype: str | None = Field(None, max_length=64)
    brand: str | None = Field(None, max_length=128)
    color_name: str | None = Field(None, max_length=64)
    rgba: str | None = Field(None, max_length=8, description="6-digit hex (RRGGBB) or 8-digit (RRGGBBAA)")
    label_weight: int = Field(1000, ge=1, le=100_000)
    core_weight: int = Field(
        250, ge=0, le=10_000
    )  # Accepted for schema parity; Spoolman-native writes use spool_weight below.
    # Optional Spoolman-native per-spool empty weight. When omitted, Spoolman
    # falls back to the filament/manufacturer empty weight.
    spool_weight: float | None = Field(None, ge=0.0, le=10_000.0)
    weight_used: float = Field(0.0, ge=0.0, le=100_000.0)
    note: str | None = Field(None, max_length=1000)
    cost_per_kg: float | None = Field(None, ge=0.0, le=1_000_000.0)
    storage_location: str | None = Field(None, max_length=255)
    # BambuStudio slicer preset for this spool. Spoolman has no native field
    # for this, so we persist it under the bambu_slicer_filament[_name] keys
    # in the spool's extra dict and read it back in _map_spoolman_spool.
    slicer_filament: str | None = Field(None, max_length=128)
    slicer_filament_name: str | None = Field(None, max_length=255)

    @field_validator("rgba")
    @classmethod
    def validate_rgba(cls, v: str | None) -> str | None:
        return _validate_rgba(v)

    @field_validator("storage_location")
    @classmethod
    def validate_storage_location(cls, v: str | None) -> str | None:
        return _validate_storage_location(v)

    @model_validator(mode="after")
    def validate_weight_consistency(self) -> SpoolmanInventoryCreate:
        # material is required only when the caller has not pre-selected a Spoolman filament
        if self.spoolman_filament_id is None and not self.material:
            raise ValueError("material is required when spoolman_filament_id is not provided")
        if self.weight_used > self.label_weight:
            raise ValueError("weight_used must not exceed label_weight")
        return self


class SpoolmanInventoryUpdate(BaseModel):
    material: str | None = Field(None, min_length=1, max_length=64)
    subtype: str | None = Field(None, max_length=64)
    brand: str | None = Field(None, max_length=128)
    color_name: str | None = Field(None, max_length=64)
    rgba: str | None = Field(None, max_length=8, description="6-digit hex (RRGGBB) or 8-digit (RRGGBBAA)")
    label_weight: int | None = Field(None, ge=1, le=100_000)
    core_weight: int | None = Field(
        None, ge=0, le=10_000
    )  # Accepted for schema parity but not persisted to Spoolman (stored on filament type, not spool)
    weight_used: float | None = Field(None, ge=0.0, le=100_000.0)
    note: str | None = Field(None, max_length=1000)
    cost_per_kg: float | None = Field(None, ge=0.0, le=1_000_000.0)
    tag_uid: str | None = Field(None, min_length=8, max_length=30, pattern=r"^[0-9A-Fa-f]+$")
    tray_uuid: str | None = Field(None, min_length=32, max_length=32, pattern=r"^[0-9A-Fa-f]+$")
    storage_location: str | None = Field(None, max_length=255)
    # BambuStudio slicer preset — persisted to Spoolman extra dict (see Create
    # schema). Pass an empty string to clear; null/omitted leaves unchanged.
    slicer_filament: str | None = Field(None, max_length=128)
    slicer_filament_name: str | None = Field(None, max_length=255)

    @field_validator("rgba")
    @classmethod
    def validate_rgba(cls, v: str | None) -> str | None:
        return _validate_rgba(v)

    @field_validator("storage_location")
    @classmethod
    def validate_storage_location(cls, v: str | None) -> str | None:
        return _validate_storage_location(v)

    @model_validator(mode="after")
    def validate_tag_fields(self) -> SpoolmanInventoryUpdate:
        # null = remove tag; non-null values rejected (use /tag endpoint to write tags)
        if self.tag_uid is not None:
            raise ValueError("tag_uid cannot be set via this endpoint; use PATCH /spools/{id}/tag to write tags")
        if self.tray_uuid is not None:
            raise ValueError("tray_uuid cannot be set via this endpoint; use PATCH /spools/{id}/tag to write tags")
        return self

    @model_validator(mode="after")
    def validate_weight_consistency(self) -> SpoolmanInventoryUpdate:
        if self.weight_used is not None and self.label_weight is not None:
            if self.weight_used > self.label_weight:
                raise ValueError("weight_used must not exceed label_weight")
        return self


class SpoolmanInventoryBulkCreate(BaseModel):
    spool: SpoolmanInventoryCreate
    quantity: int = Field(1, ge=1, le=50)


class SpoolWeightUpdate(BaseModel):
    weight_grams: float = Field(..., ge=0.0, le=100_000.0)


class SpoolTagLinkRequest(BaseModel):
    # Minimum 8 hex chars = 4-byte NFC UID (Bambu Lab hardware tags use 4-byte UIDs).
    tag_uid: str | None = Field(None, min_length=8, max_length=30, pattern=r"^[0-9A-Fa-f]+$")
    tray_uuid: str | None = Field(None, min_length=32, max_length=32, pattern=r"^[0-9A-Fa-f]+$")

    @field_validator("tag_uid")
    @classmethod
    def tag_uid_not_all_zeros(cls, v: str | None) -> str | None:
        if v is not None and all(c in "0" for c in v):
            raise ValueError("tag_uid must not be all-zero bytes")
        return v

    @model_validator(mode="after")
    def at_least_one(self) -> SpoolTagLinkRequest:
        if not self.tag_uid and not self.tray_uuid:
            raise ValueError("tag_uid or tray_uuid is required")
        return self


def _validate_spoolman_slot_shape(ams_id: int, tray_id: int) -> None:
    """Validate slot IDs accepted by Spoolman slot-assignment APIs.

    0-7 are standard AMS units. 128-191 are AMS-HT ids. 255 is the
    virtual external/loaded-spool namespace; only tray 0/1 are meaningful
    today (left/loaded spool and right external feed). The DB constraint is
    intentionally broader for backwards compatibility, but public API writes
    and exact reads should reject impossible virtual trays.
    """
    if (0 <= ams_id <= 7) or (128 <= ams_id <= 191):
        if 0 <= tray_id <= 3:
            return
        raise HTTPException(status_code=422, detail="Invalid tray ID")
    if ams_id == SPOOLMAN_EXTERNAL_AMS_ID:
        if tray_id in SPOOLMAN_DUAL_EXTERNAL_TRAY_IDS:
            return
        raise HTTPException(status_code=422, detail="External/loaded Spoolman assignments support tray_id 0 or 1")
    raise HTTPException(status_code=422, detail="Invalid AMS ID")


def _is_bambu_slot_configuration_provider(printer: Printer) -> bool:
    """Return True only for providers where assignment may configure printer-side AMS state."""
    return printer.provider in (None, "", "bambu")


class SpoolSlotAssignmentRequest(BaseModel):
    spoolman_spool_id: int = Field(..., gt=0)
    printer_id: int = Field(..., gt=0)
    # ams_id 0–7 for physical AMS units, 128–191 for AMS-HT,
    # 255 = external/virtual loaded-spool namespace.
    ams_id: int = Field(..., ge=0, le=255)
    tray_id: int = Field(..., ge=0, le=3)

    @model_validator(mode="after")
    def validate_slot_shape(self) -> SpoolSlotAssignmentRequest:
        _validate_spoolman_slot_shape(self.ams_id, self.tray_id)
        return self


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.get("/locations", response_model=list[str])
async def list_spoolman_locations(
    db: AsyncSession = Depends(get_db),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_READ),
) -> list[str]:
    """Names already used as Spoolman spool locations."""
    client = await _get_client(db)
    async with _translate_spoolman_errors():
        return await client.get_locations()


@router.get("/spools")
async def list_spools(
    include_archived: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_READ),
) -> list[dict]:
    """Return all Spoolman spools in the InventorySpool format."""
    client = await _get_client(db)
    async with _translate_spoolman_errors():
        spools = await client.get_all_spools(allow_archived=include_archived)

    mapped: list[dict] = []
    spool_ids: list[int] = []
    for s in spools:
        try:
            m = _map_spoolman_spool(s)
            mapped.append(m)
            spool_ids.append(m["id"])
        except ValueError as exc:
            logger.warning("Skipping malformed Spoolman spool (id=%r): %s", s.get("id"), exc)

    if spool_ids:
        kp_result = await db.execute(select(SpoolmanKProfile).where(SpoolmanKProfile.spoolman_spool_id.in_(spool_ids)))
        kp_by_spool: dict[int, list[dict]] = {}
        for kp in kp_result.scalars().all():
            kp_by_spool.setdefault(kp.spoolman_spool_id, []).append(_k_profile_to_dict(kp))
        for m in mapped:
            m["k_profiles"] = kp_by_spool.get(m["id"], [])

    return mapped


async def _stored_spool_assignments(db: AsyncSession, spool_id: int) -> list[dict]:
    """Describe bindings without polling printers or inferring filament presence."""
    local = await db.execute(
        select(SpoolmanSlotAssignment, Printer.name)
        .join(Printer, Printer.id == SpoolmanSlotAssignment.printer_id)
        .where(SpoolmanSlotAssignment.spoolman_spool_id == spool_id)
        .order_by(SpoolmanSlotAssignment.printer_id, SpoolmanSlotAssignment.ams_id, SpoolmanSlotAssignment.tray_id)
    )
    native = await db.execute(
        select(SpoolmanNativeSlot, Printer.name)
        .join(Printer, Printer.id == SpoolmanNativeSlot.printer_id)
        .where(SpoolmanNativeSlot.spool_id == spool_id)
        .order_by(SpoolmanNativeSlot.printer_id, SpoolmanNativeSlot.ams_id, SpoolmanNativeSlot.tray_id)
    )
    return [
        {
            "printer_id": slot.printer_id,
            "printer_name": name,
            "ams_id": slot.ams_id,
            "tray_id": slot.tray_id,
            "destination_label": (
                f"External slot {slot.tray_id + 1}"
                if slot.ams_id == 255
                else f"AMS {slot.ams_id} · slot {slot.tray_id + 1}"
            ),
            "source": "printbuddy",
        }
        for slot, name in local
    ] + [
        {
            "printer_id": slot.printer_id,
            "printer_name": name,
            "ams_id": slot.ams_id,
            "tray_id": slot.tray_id,
            "destination_label": f"E{slot.tray_id}",
            "source": "firmware_mirror",
        }
        for slot, name in native
    ]


@router.get("/spools/{spool_id}")
async def get_spool(
    spool_id: int = Path(..., gt=0),
    db: AsyncSession = Depends(get_db),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_READ),
) -> dict:
    """Return a single Spoolman spool in the InventorySpool format."""
    client = await _get_client(db)
    async with _translate_spoolman_errors():
        spool = await client.get_spool(spool_id)
    try:
        mapped = _map_spoolman_spool(spool)
    except ValueError as exc:
        logger.warning("Malformed Spoolman spool (id=%r): %s", spool_id, exc)
        raise HTTPException(status_code=502, detail="Spoolman returned malformed spool data") from exc

    kp_result = await db.execute(select(SpoolmanKProfile).where(SpoolmanKProfile.spoolman_spool_id == spool_id))
    mapped["k_profiles"] = [_k_profile_to_dict(kp) for kp in kp_result.scalars().all()]
    mapped["assignments"] = await _stored_spool_assignments(db, spool_id)
    return mapped


async def _resolve_filament_id(data: SpoolmanInventoryCreate, client: SpoolmanClient) -> int:
    """Return the Spoolman filament ID for this spool creation request.

    If spoolman_filament_id is set the caller pre-selected a catalog entry,
    so find_or_create_filament() is skipped and the ID is used directly.
    """
    if data.spoolman_filament_id is not None:
        return data.spoolman_filament_id
    # Validator guarantees material is non-None when spoolman_filament_id is None
    assert data.material is not None  # noqa: S101
    color_hex = (data.rgba or "808080FF")[:6]
    async with _translate_spoolman_errors():
        return await client.find_or_create_filament(
            material=data.material,
            subtype=data.subtype or "",
            brand=data.brand,
            color_hex=color_hex,
            label_weight=data.label_weight,
            color_name=data.color_name,
        )


@router.post("/spools")
async def create_spool(
    data: SpoolmanInventoryCreate,
    db: AsyncSession = Depends(get_db),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
) -> dict:
    """Create a new spool in Spoolman, auto-creating vendor and filament as needed."""
    client = await _get_client(db)
    filament_id = await _resolve_filament_id(data, client)

    remaining = max(0.0, data.label_weight - data.weight_used)
    try:
        async with _translate_spoolman_errors():
            spool = await client.create_spool(
                filament_id=filament_id,
                remaining_weight=remaining,
                spool_weight=data.spool_weight,
                comment=data.note or None,
                location=data.storage_location or None,
            )
    except HTTPException as exc:
        if exc.status_code == 404 and data.spoolman_filament_id is not None:
            raise HTTPException(
                status_code=404,
                detail=f"Filament {data.spoolman_filament_id} not found in Spoolman",
            ) from exc
        raise

    spool, price_warnings = await _apply_price_if_set(client, spool, data.cost_per_kg)

    # Persist slicer_filament AND color_name under the spool's extra dict
    # (mirror update_spool). Spoolman has no `color_name` field on filament
    # (#1357) so we own the round-trip ourselves.
    if data.slicer_filament is not None or data.slicer_filament_name is not None or data.color_name is not None:
        # Ensure extra fields are registered before write.
        if data.slicer_filament is not None:
            await client.ensure_extra_field("bambu_slicer_filament")
        if data.slicer_filament_name is not None:
            await client.ensure_extra_field("bambu_slicer_filament_name")
        if data.color_name is not None:
            await client.ensure_extra_field("bambu_color_name")
        new_extra: dict = {}
        if data.slicer_filament is not None:
            new_extra["bambu_slicer_filament"] = json.dumps(data.slicer_filament)
        if data.slicer_filament_name is not None:
            new_extra["bambu_slicer_filament_name"] = json.dumps(data.slicer_filament_name)
        if data.color_name is not None:
            new_extra["bambu_color_name"] = json.dumps(data.color_name)
        if new_extra:
            try:
                async with _translate_spoolman_errors():
                    spool = await client.merge_spool_extra(spool["id"], new_extra)
            except HTTPException:
                # Best-effort — the spool already exists, log and continue.
                logger.warning(
                    "Failed to persist slicer_filament/color_name for spool %s",
                    spool.get("id"),
                )

    result = _map_spoolman_spool(spool)
    if price_warnings:
        return JSONResponse(status_code=207, content={**result, "warnings": price_warnings})
    return result


@router.post("/spools/bulk")
async def bulk_create_spools(
    payload: SpoolmanInventoryBulkCreate,
    db: AsyncSession = Depends(get_db),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
) -> Response:
    """Create multiple identical spools in Spoolman."""
    client = await _get_client(db)
    data = payload.spool

    try:
        filament_id = await _resolve_filament_id(data, client)
    except HTTPException as exc:
        if exc.status_code == 404 and data.spoolman_filament_id is not None:
            raise HTTPException(
                status_code=404,
                detail=f"Filament {data.spoolman_filament_id} not found in Spoolman",
            ) from exc
        raise

    remaining = max(0.0, data.label_weight - data.weight_used)
    created: list[dict] = []
    failures: list[str] = []
    for _ in range(payload.quantity):
        try:
            spool = await client.create_spool(
                filament_id=filament_id,
                remaining_weight=remaining,
                spool_weight=data.spool_weight,
                comment=data.note or None,
                location=data.storage_location or None,
            )
        except (SpoolmanUnavailableError, SpoolmanClientError, SpoolmanNotFoundError) as exc:
            logger.warning("Bulk spool creation: one spool failed: %s", exc)
            failures.append("spool creation failed")
            continue
        try:
            spool, price_warnings = await _apply_price_if_set(client, spool, data.cost_per_kg)
        except HTTPException as exc:
            logger.warning(
                "Bulk spool %d: price update failed (HTTP %d); spool not added to created list",
                spool.get("id", 0),
                exc.status_code,
            )
            failures.append("spool created but price update failed")
            continue
        if price_warnings:
            logger.warning("Bulk spool %s created without price: %s", spool.get("id"), price_warnings)
        created.append(_map_spoolman_spool(spool))

    if not created:
        raise HTTPException(status_code=500, detail="Failed to create any spools in Spoolman")

    if len(created) < payload.quantity:
        # Some spool creations failed — return 207 Multi-Status so the caller
        # can distinguish a full success from a partial one and show a useful message.
        return JSONResponse(
            status_code=207,
            content={
                "created": created,
                "requested_count": payload.quantity,
                "failed_count": payload.quantity - len(created),
                "failures": failures,
            },
        )

    return JSONResponse(status_code=200, content=created)


@router.patch("/spools/{spool_id}")
async def update_spool(
    *,
    spool_id: int = Path(..., gt=0),
    data: SpoolmanInventoryUpdate,
    db: AsyncSession = Depends(get_db),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
) -> dict:
    """Update an existing Spoolman spool, re-linking the filament if metadata changed."""
    client = await _get_client(db)

    async with _translate_spoolman_errors():
        current = await client.get_spool(spool_id)

    cur_filament: dict = current.get("filament") or {}
    cur_vendor: dict = cur_filament.get("vendor") or {}
    cur_mat: str = (cur_filament.get("material") or "").strip()
    cur_name: str = (cur_filament.get("name") or "").strip()
    if cur_mat and cur_name.upper().startswith(cur_mat.upper()):
        cur_subtype: str = cur_name[len(cur_mat) :].strip()
    else:
        cur_subtype = cur_name

    # Resolve final values: use request value if provided, else keep current
    material = data.material if data.material is not None else cur_mat
    subtype = data.subtype if data.subtype is not None else cur_subtype
    brand = data.brand if data.brand is not None else (cur_vendor.get("name") or None)
    # color_name uses model_fields_set so explicit null (clear) is distinguishable
    # from "field omitted" (don't touch). find_or_create_filament's convention:
    # None = don't touch, "" = explicit clear, "value" = set.
    if "color_name" in data.model_fields_set:
        color_name = data.color_name if data.color_name is not None else ""
    else:
        color_name = cur_filament.get("color_name") or None
    cur_color = (cur_filament.get("color_hex") or "808080").upper().removeprefix("#")
    rgba = data.rgba if data.rgba is not None else (cur_color + "FF")
    label_weight = data.label_weight if data.label_weight is not None else int(cur_filament.get("weight") or 1000)
    # Default weight_used from the synthetic mapping (label - remaining) so an
    # edit that doesn't touch the weight field preserves Spoolman's real
    # remaining_weight after a "Reset usage to 0" — the previous code read
    # Spoolman's used_weight directly, which is 0 post-reset, so
    # `remaining = label - 0 = 1000` would overwrite the real remaining
    # the next time the user edited any other field (#1390).
    cur_remaining_raw = current.get("remaining_weight")
    if cur_remaining_raw is not None:
        synthetic_used = max(0.0, float(label_weight) - float(cur_remaining_raw))
    else:
        synthetic_used = float(current.get("used_weight") or 0)
    weight_used = data.weight_used if data.weight_used is not None else synthetic_used
    note = data.note if data.note is not None else current.get("comment")
    storage_location_changed = "storage_location" in data.model_fields_set
    storage_location = data.storage_location if storage_location_changed else None

    color_hex = rgba[:6]

    # Resolve which filament this spool should be linked to AFTER the edit.
    #
    # The old behaviour was always `find_or_create_filament`, which proliferated
    # duplicate Spoolman filaments whenever the user changed any field that
    # made up the match key (material/subtype/brand/color) — every edit minted
    # a fresh row and orphaned the previous one (#1357 follow-up). To match
    # internal-mode behaviour ([[feedback_inventory_modes_parity]]: editing a
    # spool does not proliferate new entities), prefer PATCHing the current
    # filament in place when it's a singleton.
    cur_filament_id = cur_filament.get("id")
    desired_name = f"{material} {subtype}".strip() if subtype else material
    cur_color_norm = (cur_filament.get("color_hex") or "").upper()[:6]
    cur_vendor_name = (cur_vendor.get("name") or "").strip()
    cur_weight_int = int(cur_filament.get("weight") or 0)
    metadata_unchanged = (
        cur_filament_id
        and (cur_filament.get("name") or "").strip() == desired_name
        and (cur_filament.get("material") or "").upper() == material.upper()
        and cur_color_norm == color_hex.upper()
        and cur_vendor_name.lower() == ((brand or "").strip().lower())
        and cur_weight_int == int(label_weight)
    )

    if metadata_unchanged:
        # No filament-side change at all — re-use the existing link, skip
        # find_or_create entirely so a no-op edit (e.g. just changing
        # weight_used or note) never even touches the filament catalogue.
        filament_id = cur_filament_id
    else:
        async with _translate_spoolman_errors():
            shared = await client.is_filament_shared(cur_filament_id, spool_id) if cur_filament_id else False
        if cur_filament_id and not shared:
            # Singleton filament — PATCH it in place so the user's edit lands
            # on the row their spool already points at instead of orphaning it.
            patch_body: dict = {
                "name": desired_name,
                "material": material,
                "color_hex": color_hex,
                "weight": float(label_weight),
            }
            if brand:
                vendor_id = await client.find_or_create_vendor(brand)
                patch_body["vendor_id"] = vendor_id
            async with _translate_spoolman_errors():
                await client.patch_filament(cur_filament_id, patch_body)
            filament_id = cur_filament_id
        else:
            # Filament is shared with other spools — PATCHing it in place would
            # silently rewrite their metadata too. Fall back to find-or-create
            # so only this spool's link moves.
            async with _translate_spoolman_errors():
                filament_id = await client.find_or_create_filament(
                    material=material,
                    subtype=subtype or "",
                    brand=brand,
                    color_hex=color_hex,
                    label_weight=label_weight,
                    color_name=color_name,
                )
    if not filament_id:
        raise HTTPException(status_code=500, detail="Failed to find or create filament in Spoolman")

    remaining = max(0.0, label_weight - weight_used)

    # Tag removal: clear only the "tag" key so other custom Spoolman extra fields
    # set outside Printbuddy are preserved.
    tag_nulled = (
        ("tag_uid" in data.model_fields_set or "tray_uuid" in data.model_fields_set)
        and _tag_cleared(data.tag_uid)
        and _tag_cleared(data.tray_uuid)
    )

    # Serialise tag-clear + PATCH under the per-spool extra lock to prevent a
    # concurrent merge_spool_extra call (e.g. NFC write-back) from overwriting
    # the tag key between our read and our write.
    #
    # Spoolman PATCHes extra dicts by MERGING — popping "tag" from a re-fetched
    # dict and sending the rest doesn't clear the key (Spoolman keeps the old
    # value because the key wasn't in the payload). Explicitly set the tag to
    # a JSON-encoded empty string; read-side filters strip the quotes.
    async with client.extra_lock(spool_id):
        if tag_nulled:
            # Re-fetch inside the lock so we work with fresh extra data.
            async with _translate_spoolman_errors():
                fresh = await client.get_spool(spool_id)
            cur_extra = dict(fresh.get("extra") or {})
            cur_extra["tag"] = json.dumps("")
            extra: dict | None = cur_extra
        else:
            extra = None

        async with _translate_spoolman_errors():
            updated = await client.update_spool_full(
                spool_id=spool_id,
                filament_id=filament_id,
                remaining_weight=remaining,
                comment=note or "",
                price=data.cost_per_kg,
                extra=extra,
                location=storage_location or None,
                clear_location=storage_location_changed and not storage_location,
            )

    # Persist BambuStudio slicer preset AND color_name under spool.extra.
    # Spoolman has no native fields for these — color_name was confirmed
    # absent from the FilamentUpdateParameters schema in 0.23.1 (#1357), so
    # writing `filament.color_name` was a silent no-op that left every
    # edit looking "not saved". They all round-trip via extra and get
    # unpacked in _map_spoolman_spool. Only writes when the request
    # explicitly set the field — passing null/omitting leaves the existing
    # extra entry untouched (write empty string to clear).
    sf_set = "slicer_filament" in data.model_fields_set
    sfn_set = "slicer_filament_name" in data.model_fields_set
    cn_set = "color_name" in data.model_fields_set
    if sf_set or sfn_set or cn_set:
        # Ensure extra fields are registered (Spoolman rejects PATCHes with
        # unknown keys with HTTP 400). Idempotent if startup already ran this.
        if sf_set:
            await client.ensure_extra_field("bambu_slicer_filament")
        if sfn_set:
            await client.ensure_extra_field("bambu_slicer_filament_name")
        if cn_set:
            await client.ensure_extra_field("bambu_color_name")
        new_extra: dict = {}
        if sf_set:
            new_extra["bambu_slicer_filament"] = json.dumps(data.slicer_filament or "")
        if sfn_set:
            new_extra["bambu_slicer_filament_name"] = json.dumps(data.slicer_filament_name or "")
        if cn_set:
            new_extra["bambu_color_name"] = json.dumps(data.color_name or "")
        async with _translate_spoolman_errors():
            updated = await client.merge_spool_extra(spool_id, new_extra)

    return _map_spoolman_spool(updated)


@router.delete("/spools/{spool_id}")
async def delete_spool(
    spool_id: int = Path(..., gt=0),
    db: AsyncSession = Depends(get_db),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
) -> dict:
    """Permanently delete a spool from Spoolman."""
    client = await _get_client(db)
    async with _translate_spoolman_errors():
        await client.delete_spool(spool_id)
    return {"status": "deleted"}


@router.post("/spools/{spool_id}/archive")
async def archive_spool(
    spool_id: int = Path(..., gt=0),
    db: AsyncSession = Depends(get_db),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
) -> dict:
    """Archive a spool in Spoolman (soft-delete)."""
    client = await _get_client(db)
    async with _translate_spoolman_errors():
        spool = await client.set_spool_archived(spool_id, archived=True)
    try:
        return _map_spoolman_spool(spool)
    except ValueError as exc:
        logger.warning("Malformed Spoolman spool (id=%r): %s", spool_id, exc)
        raise HTTPException(status_code=502, detail="Spoolman returned malformed spool data") from exc


@router.post("/spools/{spool_id}/restore")
async def restore_spool(
    spool_id: int = Path(..., gt=0),
    db: AsyncSession = Depends(get_db),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
) -> dict:
    """Restore an archived spool in Spoolman."""
    client = await _get_client(db)
    async with _translate_spoolman_errors():
        spool = await client.set_spool_archived(spool_id, archived=False)
    try:
        return _map_spoolman_spool(spool)
    except ValueError as exc:
        logger.warning("Malformed Spoolman spool (id=%r): %s", spool_id, exc)
        raise HTTPException(status_code=502, detail="Spoolman returned malformed spool data") from exc


@router.post("/spools/{spool_id}/reset-usage")
async def reset_spool_usage(
    spool_id: int = Path(..., gt=0),
    db: AsyncSession = Depends(get_db),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
) -> dict:
    """Zero the spool's used_weight in Spoolman without touching anything else."""
    client = await _get_client(db)
    async with _translate_spoolman_errors():
        spool = await client.reset_spool_usage(spool_id)
    try:
        return _map_spoolman_spool(spool)
    except ValueError as exc:
        logger.warning("Malformed Spoolman spool (id=%r): %s", spool_id, exc)
        raise HTTPException(status_code=502, detail="Spoolman returned malformed spool data") from exc


@router.post("/spools/reset-usage-bulk")
async def bulk_reset_spool_usage(
    payload: dict = Body(...),
    db: AsyncSession = Depends(get_db),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
) -> dict:
    """Bulk-reset used_weight to 0 across the given Spoolman spool IDs.

    Caller passes an explicit list of IDs — no "reset all" shortcut, since
    a typo on a wildcard would wipe the entire inventory's tracking.
    Returns the count of spools successfully reset; individual failures are
    logged but do not abort the batch.
    """
    spool_ids = payload.get("spool_ids")
    if not isinstance(spool_ids, list) or not spool_ids:
        raise HTTPException(status_code=400, detail="spool_ids must be a non-empty list")
    if not all(isinstance(sid, int) for sid in spool_ids):
        raise HTTPException(status_code=400, detail="spool_ids must contain integers")

    client = await _get_client(db)
    reset_count = 0
    for spool_id in spool_ids:
        try:
            async with _translate_spoolman_errors():
                await client.reset_spool_usage(spool_id)
            reset_count += 1
        except HTTPException as exc:
            logger.warning("Spoolman reset-usage failed for spool %s: %s", spool_id, exc.detail)
    return {"reset": reset_count}


@router.patch("/spools/{spool_id}/weight")
async def sync_spool_weight(
    *,
    spool_id: int = Path(..., gt=0),
    data: SpoolWeightUpdate,
    db: AsyncSession = Depends(get_db),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
) -> dict:
    """Update a spool's remaining weight from a measured gross weight.

    Computes remaining = gross_weight - tare, where tare = spool.spool_weight
    if set, else filament.spool_weight; falls back to 250 g when both unset.
    """
    client = await _get_client(db)

    async with _translate_spoolman_errors():
        current = await client.get_spool(spool_id)

    cur_filament = current.get("filament") or {}
    spool_tare = current.get("spool_weight")
    raw_tare = spool_tare if spool_tare is not None else cur_filament.get("spool_weight")
    core_weight = _safe_float(raw_tare, 250.0)
    remaining = max(0.0, data.weight_grams - core_weight)

    async with _translate_spoolman_errors():
        updated = await client.update_spool_full(spool_id=spool_id, remaining_weight=remaining)

    upd_filament = updated.get("filament") or {}
    label_weight = _safe_int(upd_filament.get("weight"), 1000)
    weight_used = max(0.0, label_weight - remaining)
    return {"status": "ok", "weight_used": weight_used}


@router.patch("/spools/{spool_id}/tag")
async def link_tag_to_spoolman_spool(
    *,
    spool_id: int = Path(..., gt=0),
    data: SpoolTagLinkRequest,
    db: AsyncSession = Depends(get_db),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
    _guard: None = Depends(guard_binding_write),
) -> dict:
    """Write an NFC tag UID or Bambu tray UUID into Spoolman's extra.tag for a spool.

    tray_uuid takes precedence over tag_uid when both are supplied.
    Returns 409 if another spool already carries the same tag.
    Uses extra_lock to serialise against concurrent extra-field writes.
    """
    client = await _get_client(db)
    tag = (data.tray_uuid or data.tag_uid).upper()
    tag_json = json.dumps(tag)

    async with client.extra_lock(spool_id):
        # Duplicate check: scan all spools for the same tag on a different spool.
        async with _translate_spoolman_errors():
            all_spools = await client.get_all_spools()
        for s in all_spools:
            s_tag = (s.get("extra") or {}).get("tag", "")
            if s_tag.strip('"').upper() == tag and s.get("id") != spool_id:
                raise HTTPException(
                    status_code=409,
                    detail=f"Tag is already assigned to spool {s['id']}",
                )

        # Re-fetch inside the lock so cur_extra reflects any concurrent update.
        async with _translate_spoolman_errors():
            current = await client.get_spool(spool_id)
        cur_extra = dict(current.get("extra") or {})
        cur_extra["tag"] = tag_json
        async with _translate_spoolman_errors():
            updated = await client.update_spool_full(spool_id=spool_id, extra=cur_extra)

    logger.info("Linked tag %s to Spoolman spool %s", tag, spool_id)
    return _map_spoolman_spool(updated)


@router.get("/slot-assignments/all", response_model=list[SpoolmanSlotAssignmentEnriched])
async def get_all_spoolman_slot_assignments(
    printer_id: int | None = Query(None, gt=0),
    db: AsyncSession = Depends(get_db),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_READ),
) -> list[SpoolmanSlotAssignmentEnriched]:
    """Return all Spoolman slot assignments enriched with printer_name and ams_label.

    ``printer_name`` is null only when the printer relation is missing
    (cascade-deleted edge case). ``ams_label`` is null when no AmsLabel row
    matches the slot's MQTT serial (or the synthetic ``f"p{pid}a{ams_id}"``
    fallback key).
    """
    query = select(SpoolmanSlotAssignment).options(selectinload(SpoolmanSlotAssignment.printer))
    if printer_id is not None:
        query = query.where(SpoolmanSlotAssignment.printer_id == printer_id)
    result = await db.execute(query)
    slots = list(result.scalars().all())

    # Build (printer_id, ams_id) -> ams_serial map from live printer states.
    # Same pattern as inventory.py:765-806 for the local /assignments endpoint.
    printer_ids = {s.printer_id for s in slots}
    serial_map: dict[tuple[int, int], str] = {}
    all_statuses = await read_all_printer_statuses(printer_manager)
    for pid in printer_ids:
        state = all_statuses.get(pid)
        if not (state and state.raw_data):
            continue
        # Some printer firmware variants wrap the AMS list in an outer dict
        # (`{"ams": [...]}`). Mirror the defense used in sync_spoolman_ams_weights
        # (line 842-844) so a wrapped payload still resolves to a list.
        ams_raw = state.raw_data.get("ams", [])
        if isinstance(ams_raw, dict):
            ams_raw = ams_raw.get("ams", [])
        if not isinstance(ams_raw, list):
            continue
        for ams_unit in ams_raw:
            if not isinstance(ams_unit, dict):
                continue
            sn = str(ams_unit.get("sn") or ams_unit.get("serial_number") or "")
            if not sn:
                continue
            try:
                serial_map[(pid, int(ams_unit.get("id", 0)))] = sn
            except (ValueError, TypeError):
                continue

    # Add synthetic fallback key (f"p{pid}a{ams_id}") for slots without a serial.
    all_serials: set[str] = set(serial_map.values())
    for s in slots:
        if (s.printer_id, s.ams_id) not in serial_map:
            all_serials.add(f"p{s.printer_id}a{s.ams_id}")

    label_by_serial: dict[str, str] = {}
    if all_serials:
        lbl_result = await db.execute(select(AmsLabel).where(AmsLabel.ams_serial_number.in_(all_serials)))
        for lbl in lbl_result.scalars().all():
            label_by_serial[lbl.ams_serial_number] = lbl.label

    def _ams_label_for(pid: int, ams_id: int) -> str | None:
        sn = serial_map.get((pid, ams_id))
        if sn and sn in label_by_serial:
            return label_by_serial[sn]
        if not sn:
            return label_by_serial.get(f"p{pid}a{ams_id}")
        return None

    enriched: list[SpoolmanSlotAssignmentEnriched] = []
    for s in slots:
        if s.printer is None:
            # FK is ondelete=CASCADE so this should be unreachable in normal
            # operation; surface it loudly if a stale row ever appears.
            logger.warning(
                "Orphaned Spoolman slot assignment: printer_id=%d (ams=%d, tray=%d, spoolman_spool_id=%d) has no Printer row",
                s.printer_id,
                s.ams_id,
                s.tray_id,
                s.spoolman_spool_id,
            )
        enriched.append(
            SpoolmanSlotAssignmentEnriched(
                printer_id=s.printer_id,
                printer_name=s.printer.name if s.printer else None,
                ams_id=s.ams_id,
                tray_id=s.tray_id,
                spoolman_spool_id=s.spoolman_spool_id,
                ams_label=_ams_label_for(s.printer_id, s.ams_id),
            )
        )
    return enriched


@router.post("/sync-ams-weights")
async def sync_spoolman_ams_weights(
    db: AsyncSession = Depends(get_db),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
):
    """Sync remaining weight back to Spoolman for all slot-assigned spools.

    Reads live AMS remain% from connected printers, computes
    remaining = label_weight * remain% / 100, and PATCHes Spoolman.
    """
    client = await _get_client(db)

    # Fetch all non-archived Spoolman spools once for label_weight lookup
    async with _translate_spoolman_errors():
        raw_spools = await client.get_all_spools(allow_archived=False)
    spool_lookup: dict[int, dict] = {s["id"]: s for s in raw_spools if s.get("id") is not None}

    result = await db.execute(select(SpoolmanSlotAssignment))
    assignments = list(result.scalars().all())

    synced = 0
    skipped = 0

    def _find_tray(ams_data: list, ams_id: int, tray_id: int) -> dict | None:
        if not ams_data:
            return None
        for ams_unit in ams_data:
            if _safe_int(ams_unit.get("id"), -1) != ams_id:
                continue
            for tray in ams_unit.get("tray", []):
                if _safe_int(tray.get("id"), -1) == tray_id:
                    return tray
        return None

    for assignment in assignments:
        spool_dict = spool_lookup.get(assignment.spoolman_spool_id)
        if not spool_dict:
            logger.debug("Spoolman AMS sync: spool %d not found in Spoolman, skipping", assignment.spoolman_spool_id)
            skipped += 1
            continue

        label_weight = _safe_int((spool_dict.get("filament") or {}).get("weight"), 1000)
        if label_weight <= 0:
            logger.debug("Spoolman AMS sync: spool %d has no label_weight, skipping", assignment.spoolman_spool_id)
            skipped += 1
            continue

        state = await read_printer_status(printer_manager, assignment.printer_id)
        if not state or not state.raw_data:
            logger.info(
                "Spoolman AMS sync: printer %d not connected, skipping spool %d",
                assignment.printer_id,
                assignment.spoolman_spool_id,
            )
            skipped += 1
            continue

        ams_raw = state.raw_data.get("ams", [])
        if isinstance(ams_raw, dict):
            ams_raw = ams_raw.get("ams", [])
        tray = _find_tray(ams_raw, assignment.ams_id, assignment.tray_id)
        if not tray:
            logger.info(
                "Spoolman AMS sync: no tray data for spool %d (printer %d AMS%d-T%d)",
                assignment.spoolman_spool_id,
                assignment.printer_id,
                assignment.ams_id,
                assignment.tray_id,
            )
            skipped += 1
            continue

        if tray.get("native_spoolman") is True:
            skipped += 1
            continue

        remain_raw = tray.get("remain")
        if remain_raw is None:
            logger.debug(
                "Spoolman AMS sync: no remain value for spool %d (tray %d/%d), skipping",
                assignment.spoolman_spool_id,
                assignment.ams_id,
                assignment.tray_id,
            )
            skipped += 1
            continue

        try:
            remain_val = int(remain_raw)
        except (TypeError, ValueError):
            logger.debug(
                "Spoolman AMS sync: non-numeric remain=%r for spool %d, skipping",
                remain_raw,
                assignment.spoolman_spool_id,
            )
            skipped += 1
            continue

        if remain_val < 0 or remain_val > 100:
            logger.debug("Spoolman AMS sync: invalid remain=%s for spool %d", remain_raw, assignment.spoolman_spool_id)
            skipped += 1
            continue

        remaining = round(label_weight * remain_val / 100.0, 1)
        try:
            async with _translate_spoolman_errors():
                await client.update_spool_full(assignment.spoolman_spool_id, remaining_weight=remaining)
            logger.info(
                "Spoolman AMS sync: spool %d remaining set to %s g (remain=%d%%)",
                assignment.spoolman_spool_id,
                remaining,
                remain_val,
            )
            synced += 1
        except HTTPException as exc:
            if exc.status_code == 404:
                logger.warning(
                    "Spoolman AMS sync: spool %d not found in Spoolman (404), skipping",
                    assignment.spoolman_spool_id,
                )
            else:
                logger.warning(
                    "Spoolman AMS sync: failed to update spool %d (HTTP %d)",
                    assignment.spoolman_spool_id,
                    exc.status_code,
                )
            skipped += 1

    return {"synced": synced, "skipped": skipped}


async def _assign_spoolman_slot_impl(
    body: SpoolSlotAssignmentRequest,
    db: AsyncSession = Depends(get_db),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
    *,
    include_sync_result: bool = False,
    since: int | None = None,
) -> dict:
    """Assign a Spoolman spool to a printer AMS slot (stored in local DB only).

    Raises 404 if the printer does not exist or the spool is not found in Spoolman.
    Location synchronization is best-effort for printers that opted in.
    """

    client = await _get_client(db)
    result = await db.execute(select(Printer).where(Printer.id == body.printer_id))
    printer = result.scalar_one_or_none()
    if not printer:
        raise HTTPException(status_code=404, detail="Printer not found")

    # Verify the Spoolman spool exists before committing to local DB.
    # This prevents ghost rows pointing at non-existent spool IDs.
    async with _translate_spoolman_errors():
        spool = await client.get_spool(body.spoolman_spool_id)

    previous = (
        await db.execute(
            select(SpoolmanSlotAssignment).where(
                SpoolmanSlotAssignment.printer_id == body.printer_id,
                SpoolmanSlotAssignment.ams_id == body.ams_id,
                SpoolmanSlotAssignment.tray_id == body.tray_id,
            )
        )
    ).scalar_one_or_none()
    previous_spool_id = previous.spoolman_spool_id if previous else None
    if printer.spoolman_location_sync_enabled:
        other_binding = (
            await db.execute(
                select(SpoolmanSlotAssignment.id).where(
                    SpoolmanSlotAssignment.spoolman_spool_id == body.spoolman_spool_id,
                    SpoolmanSlotAssignment.printer_id != body.printer_id,
                )
            )
        ).first()
        if other_binding:
            raise HTTPException(
                status_code=409, detail="Unassign this spool from its previous printer before moving it"
            )

    # Spool confirmed in Spoolman — upsert into local slot-assignment table
    # assigned_at is intentionally not refreshed on re-assign (original timestamp preserved)
    printer_side_status = "unavailable"
    with completion_guard.writing(body.printer_id, since=since):
        try:
            await db.execute(
                text(
                    "INSERT INTO spoolman_slot_assignments"
                    " (printer_id, ams_id, tray_id, spoolman_spool_id)"
                    " VALUES (:printer_id, :ams_id, :tray_id, :spool_id)"
                    " ON CONFLICT(printer_id, ams_id, tray_id)"
                    " DO UPDATE SET spoolman_spool_id = excluded.spoolman_spool_id"
                ),
                {
                    "printer_id": body.printer_id,
                    "ams_id": body.ams_id,
                    "tray_id": body.tray_id,
                    "spool_id": body.spoolman_spool_id,
                },
            )
            await db.commit()
        except Exception as exc:
            await db.rollback()
            logger.error("Failed to persist slot assignment: %s", exc)
            raise HTTPException(status_code=500, detail="Failed to save slot assignment") from exc

        await reconcile_spool_locations(db, client, {body.spoolman_spool_id, previous_spool_id or 0})

        # #1457: clear stale fallback-tag links on OTHER spools still bound to this
        # slot. Without this, a non-RFID slot's deterministic fallback tag stays
        # attached to the previous spool in Spoolman's extra.tag and re-surfaces in
        # the hover card whenever the local slot assignment is removed.
        if printer.serial_number:
            await _clear_stale_slot_fallback_tag_links(
                client,
                printer_serial=printer.serial_number,
                ams_id=body.ams_id,
                tray_id=body.tray_id,
                keep_spool_id=body.spoolman_spool_id,
            )

    mapped = _map_spoolman_spool(spool)

    # Fetch K-profiles before the MQTT try block so we can use async DB access.
    kp_rows_result = await db.execute(
        select(SpoolmanKProfile).where(
            SpoolmanKProfile.spoolman_spool_id == body.spoolman_spool_id,
            SpoolmanKProfile.printer_id == body.printer_id,
        )
    )
    kp_rows = kp_rows_result.scalars().all()

    # Auto-configure Bambu AMS/external slots via MQTT (best-effort; slot assignment is already persisted).
    # Non-Bambu loaded-spool assignments (PrusaLink/Klipper/Elegoo SDCP) are local/Spoolman
    # accounting state only; never route them into Bambu-only AMS commands.
    try:
        mqtt_client = (
            printer_manager.get_client(body.printer_id) if _is_bambu_slot_configuration_provider(printer) else None
        )
        if mqtt_client:
            raw_material = mapped.get("material") or ""
            brand = mapped.get("brand") or ""
            subtype = mapped.get("subtype") or ""
            tray_type = effective_bambu_material(raw_material, subtype)
            display_material = raw_material or tray_type
            if brand:
                tray_sub_brands = f"{brand} {display_material} {subtype}".strip()
            elif subtype:
                tray_sub_brands = f"{display_material} {subtype}".strip()
            else:
                tray_sub_brands = display_material

            tray_color = (mapped.get("rgba") or "808080FF").upper()
            if len(tray_color) == 6:
                tray_color = tray_color + "FF"

            material_upper = tray_type.upper().strip()
            tray_info_idx = generic_bambu_filament_id(material_upper)
            setting_id = ""

            temp_defaults = MATERIAL_TEMPS.get(material_upper, (200, 240))
            temp_min = mapped.get("nozzle_temp_min") or temp_defaults[0]
            temp_max = temp_defaults[1]

            # Pull printer state from printer_manager. The previous
            # `mqtt_client.printer_state` access via hasattr always returned
            # None (the attribute is `state`, not `printer_state`), so the
            # K-profile cascade silently skipped state.kprofiles, defaulted
            # nozzle_diameter to 0.4, and left slot_extruder unset.
            state = await read_printer_status(printer_manager, body.printer_id)
            nozzle_diameter = "0.4"
            if state and state.nozzles:
                nd = state.nozzles[0].nozzle_diameter
                if nd:
                    nozzle_diameter = nd

            slot_extruder = None
            if state and state.ams_extruder_map:
                if body.ams_id == 255:
                    # External slots: ext-L (tray 0) → extruder 1, ext-R (tray 1) → extruder 0
                    # tray_id 0→1, 1→0
                    slot_extruder = 1 - body.tray_id
                else:
                    slot_extruder = state.ams_extruder_map.get(str(body.ams_id))

            # Prefer exact extruder match, fall back to extruder-agnostic kp
            # for the same nozzle. Hard-skipping on mismatch silently dropped
            # valid stored profiles when the AMS-extruder mapping had shifted.
            exact_kp = None
            fallback_kp = None
            for kp in kp_rows:
                if kp.nozzle_diameter != nozzle_diameter or kp.cali_idx is None:
                    continue
                if slot_extruder is not None and kp.extruder is not None and kp.extruder == slot_extruder:
                    exact_kp = kp
                    break
                if fallback_kp is None:
                    fallback_kp = kp
            matching_kp = exact_kp or fallback_kp

            # Resolve the printer-side calibration entry by cali_idx so we
            # know the authoritative filament_id (the printer indexes its
            # calibration table by filament_id, not setting_id).
            printer_kp = None
            if matching_kp and state and state.kprofiles:
                for pkp in state.kprofiles:
                    if pkp.slot_id == matching_kp.cali_idx and pkp.nozzle_diameter == nozzle_diameter:
                        printer_kp = pkp
                        break
                if printer_kp is None:
                    logger.warning(
                        "Spoolman assign: cali_idx=%d not present in printer's "
                        "calibration table — stored kp may be stale.",
                        matching_kp.cali_idx,
                    )

            # Realign the slot's filament context (tray_info_idx + setting_id)
            # to the kp's calibration context. Without this, ams_filament_setting
            # declares the slot under generic PLA while extrusion_cali_sel points
            # the cali_idx at a different preset — the printer can't link them
            # and falls back to the default profile. P-prefix local presets are
            # valid for tray_info_idx; PFUS-prefix cloud-user presets are not
            # (the slicer rejects them).
            effective_tray_info_idx = tray_info_idx
            effective_setting_id = setting_id
            if printer_kp and printer_kp.filament_id:
                if not printer_kp.filament_id.startswith("PFUS"):
                    effective_tray_info_idx = printer_kp.filament_id
                if printer_kp.setting_id:
                    effective_setting_id = printer_kp.setting_id
            elif matching_kp and matching_kp.setting_id:
                derived = normalize_slicer_filament(matching_kp.setting_id)[0]
                if derived and not derived.startswith("PFUS"):
                    effective_tray_info_idx = derived
                effective_setting_id = matching_kp.setting_id
            if effective_tray_info_idx != tray_info_idx or effective_setting_id != setting_id:
                logger.info(
                    "Spoolman assign: realigning tray_info_idx %r → %r, setting_id %r → %r (kp_id=%s, source=%s)",
                    tray_info_idx,
                    effective_tray_info_idx,
                    setting_id,
                    effective_setting_id,
                    matching_kp.id if matching_kp else None,
                    "printer" if printer_kp else "stored",
                )

            metadata_sent = mqtt_client.ams_set_filament_setting(
                ams_id=body.ams_id,
                tray_id=body.tray_id,
                tray_info_idx=effective_tray_info_idx,
                tray_type=tray_type,
                tray_sub_brands=tray_sub_brands,
                tray_color=tray_color,
                nozzle_temp_min=temp_min,
                nozzle_temp_max=temp_max,
                setting_id=effective_setting_id,
            )
            printer_side_status = "transmitted" if metadata_sent else "failed"

            if matching_kp and matching_kp.cali_idx is not None:
                # Use printer-reported filament_id when available, otherwise
                # fall back to the realigned tray_info_idx so both commands
                # reference the same filament context.
                cali_filament_id = (
                    printer_kp.filament_id if printer_kp and printer_kp.filament_id else None
                ) or effective_tray_info_idx
                calibration_sent = mqtt_client.extrusion_cali_sel(
                    ams_id=body.ams_id,
                    tray_id=body.tray_id,
                    cali_idx=matching_kp.cali_idx,
                    filament_id=cali_filament_id,
                    nozzle_diameter=nozzle_diameter,
                )
                if not calibration_sent:
                    printer_side_status = "failed"
                logger.info(
                    "Spoolman assign: applied K-profile cali_idx=%d "
                    "(kp_id=%d, filament_id=%s) for spool %d on printer %d AMS%d-T%d",
                    matching_kp.cali_idx,
                    matching_kp.id,
                    cali_filament_id,
                    body.spoolman_spool_id,
                    body.printer_id,
                    body.ams_id,
                    body.tray_id,
                )
            else:
                # No stored K-profile for this spool — always reset the slot to
                # Default K (cali_idx=-1). The live cali_idx belongs to whatever
                # filament was there before, so preserving it would apply the
                # wrong filament's calibration to the new spool.
                calibration_sent = mqtt_client.extrusion_cali_sel(
                    ams_id=body.ams_id,
                    tray_id=body.tray_id,
                    cali_idx=-1,
                    filament_id=effective_tray_info_idx,
                    nozzle_diameter=nozzle_diameter,
                )
                if not calibration_sent:
                    printer_side_status = "failed"
                logger.info(
                    "No stored K-profile for Spoolman spool %d — reset slot to Default K (cali_idx=-1)",
                    body.spoolman_spool_id,
                )

            logger.info(
                "Auto-configured AMS slot ams=%d tray=%d for Spoolman spool %d on printer %d",
                body.ams_id,
                body.tray_id,
                body.spoolman_spool_id,
                body.printer_id,
            )
    except Exception:
        printer_side_status = "failed"
        logger.exception(
            "Failed to auto-configure AMS slot for Spoolman spool %d (printer=%d, ams=%d, tray=%d)",
            body.spoolman_spool_id,
            body.printer_id,
            body.ams_id,
            body.tray_id,
        )

    return {"spool": mapped, "printer_side": printer_side_status} if include_sync_result else mapped


@router.post("/slot-assignments")
async def assign_spoolman_slot(
    body: SpoolSlotAssignmentRequest,
    db: AsyncSession = Depends(get_db),
    user: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
) -> dict:
    """Preserve the existing API while serializing writes to each destination."""
    since = completion_guard.mark()
    async with _binding_write_lock(body.spoolman_spool_id, body.printer_id, body.ams_id, body.tray_id):
        return await _assign_spoolman_slot_impl(body, db, user, since=since)


class ConfirmedSpoolAssignment(BaseModel):
    spoolman_spool_id: int = Field(gt=0)
    printer_id: int = Field(gt=0)
    ams_id: int = Field(ge=0)
    tray_id: int = Field(ge=0)
    expected_spool_id: int | None = Field(default=None, ge=1)
    expected_slot_fingerprint: str
    replacement_acknowledged: bool = False


# Anything not listed as safe stays blocked, including states we do not know.
_FILAMENT_SAFE_STATES = frozenset({"IDLE", "FINISH"})
_BLOCKED_STATE_REASONS = {
    "RUNNING": "A print is in progress. Wait for it to finish before changing filament.",
    "PAUSE": "A print is paused. Finish or stop it before changing filament.",
    "PREPARE": "The printer is preparing a print. Try again once it is idle.",
    "SLICING": "The printer is preparing a print. Try again once it is idle.",
    "FAILED": "The last print failed or was cancelled. Return the printer to idle before changing filament.",
}
_UNKNOWN_STATE_REASON = "The printer's status can't be confirmed as safe. Check the printer and try again."


def _confirmed_slot(
    printer: Printer, state, client, ams_id: int, tray_id: int, local: dict, *,
    requested_spool_id: int | None = None, native_supported: bool | None = None,
) -> dict:
    """Describe one reported destination; unknown occupancy fails closed."""
    reason = None
    physical_id = None
    if not state or not state.connected:
        reason = "Printer is disconnected or its status is stale"
    elif state.state not in _FILAMENT_SAFE_STATES:
        reason = _BLOCKED_STATE_REASONS.get(state.state, _UNKNOWN_STATE_REASON)
    elif completion_guard.is_active(printer.id):
        # Checked after the state: the hold is taken before FINISH is published.
        reason = FINALIZING_MESSAGE
    units = state.raw_data.get("ams") if state and isinstance(state.raw_data, dict) else None
    unit = next((u for u in units if isinstance(u, dict) and _safe_int(u.get("id"), -1) == ams_id), None) if isinstance(units, list) else None
    is_u1 = bool(unit and unit.get("module_type") == "snapmaker_u1")
    if is_u1:
        if unit.get("native_spoolman_snapshot_complete") is not True:
            reason = "U1 toolhead snapshot is incomplete"
        elif not client or not (
            native_supported if native_supported is not None else getattr(client, "supports_u1_spool_assignment", lambda: False)()
        ):
            reason = "SET_SPOOL_ID is unavailable in the connected firmware"
    elif printer.provider not in (None, "", "bambu"):
        reason = "This printer has no verified assignment mechanism"
    elif not client or not hasattr(client, "ams_set_filament_setting"):
        reason = "Bambu printer control connection is unavailable"
    trays = unit.get("tray") if unit else None
    if ams_id == 255 and not is_u1 and state and isinstance(state.raw_data, dict):
        trays = state.raw_data.get("vt_tray")
        if isinstance(trays, dict):
            trays = [trays]
    reported_id = tray_id + 254 if ams_id == 255 else tray_id
    tray = next((t for t in trays if isinstance(t, dict) and _safe_int(t.get("id"), -1) == reported_id), None) if isinstance(trays, list) else None
    if not tray:
        reason = "Slot is not present in the current printer report"
    elif is_u1:
        physical_id = tray.get("spoolman_spool_id")
        if physical_id is not None and (type(physical_id) is not int or physical_id <= 0):
            reason = "U1 reported an invalid physical spool ID"
        elif reason is None and (physical_id is None or physical_id != requested_spool_id):
            presence = tray.get("u1_presence")
            if presence not in {"loaded", "preloaded", "detected", "absent"}:
                reason = "U1 filament occupancy is uncertain"
            elif physical_id is None and presence != "absent":
                reason = "Filament is loaded but its physical spool ID is unknown"
    else:
        physical_id = local.get((printer.id, ams_id, tray_id))
        if physical_id is None and tray.get("state") not in (9, 10):
            reason = "A physical spool may be loaded but its ID is unknown"
        try:
            _validate_spoolman_slot_shape(ams_id, tray_id)
        except HTTPException:
            reason = "This reported slot shape is not supported"
    if is_u1 and (ams_id != 0 or tray_id not in range(4)):
        reason = "Invalid U1 toolhead"
    fingerprint = json.dumps(
        [tray.get(key) for key in ("state", "tray_uuid", "tag_uid", "tray_color", "tray_type", "spoolman_spool_id", "filament_detected")]
        if tray else [],
        default=str,
    )
    if is_u1 and tray:
        fingerprint = json.dumps([fingerprint, tray.get("u1_presence"), tray.get("u1_assignment_known")])
    return {
        "ams_id": ams_id, "tray_id": tray_id,
        "label": f"T{tray_id}" if is_u1 else f"External slot {tray_id}" if ams_id == 255 else f"AMS {ams_id} · slot {tray_id}",
        "current_spool_id": physical_id,
        "tray_state": tray.get("state") if tray else None,
        "fingerprint": fingerprint,
        "replacement_required": physical_id is not None,
        **(
            {
                "u1_presence": tray.get("u1_presence"),
                "u1_assignment_known": unit.get("native_spoolman_snapshot_complete") is True,
            }
            if is_u1 and tray
            else {}
        ),
        "color": tray.get("tray_color") if tray else None,
        "material": tray.get("tray_type") if tray else None,
        "filament_name": tray.get("filament_name") if tray else None,
        "available": reason is None, "reason": reason,
        "mechanism": "u1_native" if is_u1 else "bambu" if printer.provider in (None, "", "bambu") else "unsupported",
    }


@router.get("/confirmed-assignments/preview")
async def preview_confirmed_spool_assignment(
    db: AsyncSession = Depends(get_db),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_READ),
) -> dict:
    printers = list((await db.execute(select(Printer).where(Printer.is_active.is_(True)))).scalars().all())
    bindings = list((await db.execute(select(SpoolmanSlotAssignment))).scalars().all())
    local = {(b.printer_id, b.ams_id, b.tray_id): b.spoolman_spool_id for b in bindings}
    result = []
    for printer in printers:
        state = await read_printer_status(printer_manager, printer.id)
        client = printer_manager.get_client(printer.id)
        units = state.raw_data.get("ams") if state and isinstance(state.raw_data, dict) else None
        slots = []
        if isinstance(units, list):
            for unit in units:
                if not isinstance(unit, dict) or _safe_int(unit.get("id"), -1) < 0:
                    continue
                for tray in unit.get("tray", []):
                    if isinstance(tray, dict) and _safe_int(tray.get("id"), -1) >= 0:
                        slots.append(_confirmed_slot(printer, state, client, _safe_int(unit["id"], -1), _safe_int(tray["id"], -1), local))
        if printer.provider in (None, "", "bambu") and state and isinstance(state.raw_data, dict):
            external = state.raw_data.get("vt_tray") or []
            for tray in [external] if isinstance(external, dict) else external if isinstance(external, list) else []:
                if isinstance(tray, dict) and _safe_int(tray.get("id"), -1) in (254, 255):
                    slots.append(_confirmed_slot(printer, state, client, 255, _safe_int(tray["id"], -1) - 254, local))
        result.append({"printer_id": printer.id, "name": printer.name, "slots": slots})
    return {"printers": result}


@router.post("/confirmed-assignments")
async def confirm_spool_assignment(
    body: ConfirmedSpoolAssignment,
    db: AsyncSession = Depends(get_db),
    user: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
) -> dict:
    since = completion_guard.mark()
    client = await _get_client(db)
    async with _translate_spoolman_errors():
        spool = await client.get_spool(body.spoolman_spool_id)
    if spool.get("archived") or spool.get("archived_at"):
        raise HTTPException(409, "Archived spools cannot be assigned")
    async with _binding_write_lock(body.spoolman_spool_id, body.printer_id, body.ams_id, body.tray_id):
        printer = await db.get(Printer, body.printer_id)
        if not printer or not printer.is_active:
            raise HTTPException(404, "Printer not found")
        location_enabled = printer.spoolman_location_sync_enabled
        location_name = printer.spoolman_location
        # A cached or superseded sample could repeat a command that already landed.
        state = await read_printer_status(printer_manager, body.printer_id, after=time.monotonic())
        if state is None:
            raise HTTPException(409, "Could not get a current report from the printer; refresh the preview")
        printer_client = printer_manager.get_client(body.printer_id)
        local_rows = await db.execute(select(SpoolmanSlotAssignment).where(SpoolmanSlotAssignment.printer_id == body.printer_id))
        local = {(row.printer_id, row.ams_id, row.tray_id): row.spoolman_spool_id for row in local_rows.scalars()}
        slot = _confirmed_slot(
            printer, state, printer_client, body.ams_id, body.tray_id, local,
            requested_spool_id=body.spoolman_spool_id,
        )
        if not slot["available"]:
            raise HTTPException(409, slot["reason"])
        if slot["current_spool_id"] != body.expected_spool_id:
            raise HTTPException(409, "Slot assignment changed; refresh the preview")
        if slot["fingerprint"] != body.expected_slot_fingerprint:
            raise HTTPException(409, "Printer slot changed; refresh the preview")
        if slot["current_spool_id"] == body.spoolman_spool_id:
            return {"outcome": "no_op", "printer_side": "unchanged", "printbuddy": "unchanged", "location": "unchanged"}
        if slot["replacement_required"] and not body.replacement_acknowledged:
            raise HTTPException(409, "Confirm that the previous spool has been physically removed")
        other_local = await db.execute(
            select(SpoolmanSlotAssignment.id).where(
                SpoolmanSlotAssignment.spoolman_spool_id == body.spoolman_spool_id,
                SpoolmanSlotAssignment.printer_id != body.printer_id,
            )
        )
        other_native = await db.execute(
            text("SELECT printer_id FROM spoolman_native_slots WHERE spool_id = :spool_id AND printer_id != :printer_id LIMIT 1"),
            {"spool_id": body.spoolman_spool_id, "printer_id": body.printer_id},
        )
        if other_local.first() or other_native.first():
            raise HTTPException(409, "This spool is still assigned to another printer")
        if slot["mechanism"] == "u1_native":
            # The complete report used to validate this destination is more
            # current than the mirror and includes assignments even when unloaded.
            if any(
                tray.get("spoolman_spool_id") == body.spoolman_spool_id
                and _safe_int(tray.get("id"), -1) != body.tray_id
                for unit in state.raw_data["ams"]
                if isinstance(unit, dict) and unit.get("module_type") == "snapmaker_u1"
                for tray in unit["tray"]
                if isinstance(tray, dict)
            ):
                raise HTTPException(409, "This spool is still assigned to another toolhead on this printer")
            try:
                printer_client.assign_u1_spool(body.tray_id, body.spoolman_spool_id)
            except Exception as exc:
                logger.warning("U1 assignment command returned an error: %s", exc)
            verified = await _verify_u1_command(body.printer_id, body.tray_id, body.spoolman_spool_id, time.monotonic())
            if verified is None:
                return {"outcome": "unverified", "printer_side": "unverified", "printbuddy": "unchanged", "location": "unchanged"}
            from backend.app.services.spoolman_location_sync import sync_native_spool_slots

            mirror_status = "saved"
            try:
                await sync_native_spool_slots(db, client, body.printer_id, verified)
                location = "disabled"
                if location_enabled:
                    # A status callback may have mirrored the slot before this request.
                    # Reconcile explicitly so a prior location PATCH failure can retry.
                    await reconcile_spool_locations(db, client, {body.spoolman_spool_id, body.expected_spool_id or 0})
                    actual = await client.get_spool(body.spoolman_spool_id)
                    location = "synchronized" if location_name and actual.get("location") == location_name else "failed"
            except Exception:
                logger.exception("U1 assignment verified but native mirror/location update failed")
                mirror_status = "failed"
                location = "failed"
            return {"outcome": "success" if location != "failed" and mirror_status == "saved" else "partial_success", "printer_side": "verified", "printbuddy": mirror_status, "location": location}
        try:
            _validate_spoolman_slot_shape(body.ams_id, body.tray_id)
            legacy_result = await _assign_spoolman_slot_impl(SpoolSlotAssignmentRequest(spoolman_spool_id=body.spoolman_spool_id, printer_id=body.printer_id, ams_id=body.ams_id, tray_id=body.tray_id), db, user, include_sync_result=True, since=since)
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(502, "PrintBuddy assignment failed") from exc
        # Legacy MQTT publish confirms transmission only; firmware acceptance is not verified.
        location = "disabled"
        if location_enabled:
            try:
                async with _translate_spoolman_errors():
                    updated = await client.get_spool(body.spoolman_spool_id)
                location = "synchronized" if location_name and updated.get("location") == location_name else "failed"
            except Exception:
                location = "failed"
        printer_side = "failed" if legacy_result.get("printer_side") == "failed" else "unverified"
        return {"outcome": "partial_success", "printer_side": printer_side, "printbuddy": "saved", "location": location}


class SpoolReturnBinding(BaseModel):
    spoolman_spool_id: int = Field(gt=0)
    printer_id: int = Field(gt=0)
    ams_id: int = Field(ge=0, le=255)
    tray_id: int = Field(ge=0, le=3)


class ConfirmedSpoolReturn(SpoolReturnBinding):
    expected_slot_fingerprint: str
    removal_acknowledged: bool = False


async def _return_preview(db: AsyncSession, binding: SpoolReturnBinding) -> dict:
    printer = await db.get(Printer, binding.printer_id)
    if not printer or not printer.is_active:
        raise HTTPException(404, "Printer not found")
    local = await db.scalar(
        select(SpoolmanSlotAssignment).where(
            SpoolmanSlotAssignment.printer_id == printer.id,
            SpoolmanSlotAssignment.ams_id == binding.ams_id,
            SpoolmanSlotAssignment.tray_id == binding.tray_id,
        )
    )
    client = printer_manager.get_client(printer.id)
    native_supported = await asyncio.to_thread(getattr(client, "supports_u1_spool_assignment", lambda: False))
    state = await read_printer_status(printer_manager, printer.id, after=time.monotonic())
    if printer_manager.get_client(printer.id) is not client or (isinstance(client, BambuMQTTClient) and client.is_stale()):
        state = None
    slot = _confirmed_slot(
        printer, state, client, binding.ams_id, binding.tray_id,
        {(printer.id, binding.ams_id, binding.tray_id): local.spoolman_spool_id if local else None},
        requested_spool_id=binding.spoolman_spool_id, native_supported=native_supported,
    )
    reason = slot["reason"]
    if slot["current_spool_id"] != binding.spoolman_spool_id:
        reason = reason or "The selected spool is no longer assigned to this slot"
    native = slot["mechanism"] == "u1_native"
    if native:
        trays = _u1_return_trays(state)
        if trays is None:
            reason = reason or "U1 toolhead snapshot is incomplete"
        elif slot.get("u1_presence") != "absent":
            reason = reason or "The U1 must report this toolhead as unloaded"
    if slot["mechanism"] == "bambu":
        # State 10 still indicates a physically present AMS spool. A reported
        # external holder may be sensorless, so require the user's confirmation.
        tray_state = slot["tray_state"]
        if tray_state is not None:
            tray_state = _safe_int(tray_state, -1)
        if binding.ams_id == SPOOLMAN_EXTERNAL_AMS_ID:
            if tray_state not in (None, 9):
                reason = reason or "The printer has not reported this external feed as ready for removal"
        elif tray_state != 9:
            reason = reason or "The AMS must report this slot as physically empty"
    label = (
        f"E{binding.tray_id}" if native
        else f"External slot {binding.tray_id + 1}" if binding.ams_id == SPOOLMAN_EXTERNAL_AMS_ID
        else f"AMS {binding.ams_id} · slot {binding.tray_id + 1}"
    )
    fingerprint = json.dumps(
        [
            binding.model_dump(include=set(SpoolReturnBinding.model_fields)),
            slot["fingerprint"],
            (local.id, local.assigned_at) if local and not native else None,
            printer.spoolman_location_sync_enabled,
        ],
        default=str,
    )
    return {
        "printer_name": printer.name, "label": label,
        "fingerprint": fingerprint, "available": reason is None, "reason": reason,
        "firmware_rfid_warning": native, "location_enabled": printer.spoolman_location_sync_enabled,
    }


@router.get("/confirmed-returns/preview")
async def preview_spool_return(
    printer_id: int = Query(..., gt=0),
    ams_id: int = Query(..., ge=0, le=255),
    tray_id: int = Query(..., ge=0, le=3),
    spoolman_spool_id: int = Query(..., gt=0),
    db: AsyncSession = Depends(get_db),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_READ),
) -> dict:
    binding = SpoolReturnBinding(printer_id=printer_id, ams_id=ams_id, tray_id=tray_id, spoolman_spool_id=spoolman_spool_id)
    return await _return_preview(db, binding)


def _u1_return_trays(state) -> dict[int, dict] | None:
    if not state or not state.connected or not isinstance(state.raw_data, dict):
        return None
    units = state.raw_data.get("ams")
    if not isinstance(units, list) or len(units) != 1 or not isinstance(units[0], dict):
        return None
    unit = units[0]
    if unit.get("id") != 0 or unit.get("module_type") != "snapmaker_u1" or unit.get("native_spoolman_snapshot_complete") is not True:
        return None
    trays = unit.get("tray")
    if not isinstance(trays, list) or len(trays) != 4:
        return None
    by_id = {}
    for tray in trays:
        if not isinstance(tray, dict) or type(tray.get("id")) is not int or tray.get("u1_assignment_known") is not True:
            return None
        if "spoolman_spool_id" not in tray:
            return None
        spool_id = tray["spoolman_spool_id"]
        if (spool_id is not None and (type(spool_id) is not int or spool_id <= 0)) or tray.get("native_spoolman") is not (spool_id is not None):
            return None
        by_id[tray["id"]] = tray
    return by_id if by_id.keys() == {0, 1, 2, 3} else None


_U1_VERIFY_ATTEMPTS = 6
_U1_VERIFY_DELAY = 0.4
# Longest the request and its binding locks wait for verification.
_U1_VERIFY_DEADLINE = 20.0


async def _verify_u1_command(printer_id: int, tray_id: int, expected: int | None, after: float) -> list | None:
    """Observe one native command's result; ``expected=None`` means a reported zero.

    Read-only. Only a complete four-toolhead snapshot from a refresh started
    after ``after`` counts. A refresh that is superseded or fails yields no
    evidence either way, so it is retried. The deadline abandons only this
    caller's wait; the shared refresh carries on for its other readers.
    """
    client = printer_manager.get_client(printer_id)
    deadline = time.monotonic() + _U1_VERIFY_DEADLINE
    reason = "no attempt completed"
    attempt = 0
    while attempt < _U1_VERIFY_ATTEMPTS:
        if attempt:
            await asyncio.sleep(_U1_VERIFY_DELAY)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            reason = f"deadline expired; last result: {reason}"
            break
        attempt += 1
        if printer_manager.get_client(printer_id) is not client:
            reason = "printer connection was replaced"
            break
        try:
            state = await asyncio.wait_for(read_printer_status(printer_manager, printer_id, after=after), remaining)
        except asyncio.TimeoutError:
            reason = "deadline expired waiting for a status refresh"
            break
        trays = _u1_return_trays(state)
        if state is None:
            reason = "status refresh was superseded or failed"
        elif not state.connected:
            reason = "printer disconnected"
        elif trays is None:
            reason = "toolhead assignment snapshot is incomplete or contradictory"
        elif trays[tray_id]["spoolman_spool_id"] != expected:
            reason = f"toolhead E{tray_id} reports spool {trays[tray_id]['spoolman_spool_id'] or 0}"
        else:
            logger.info(
                "U1 printer %s E%s verified spool %s on attempt %s", printer_id, tray_id, expected or 0, attempt
            )
            return state.raw_data["ams"]
        logger.info("U1 printer %s E%s verification attempt %s: %s", printer_id, tray_id, attempt, reason)
    logger.warning(
        "U1 printer %s E%s spool %s unverified after %s attempts: %s",
        printer_id, tray_id, expected or 0, attempt, reason,
    )
    return None


@router.post("/confirmed-returns")
async def confirm_spool_return(
    body: ConfirmedSpoolReturn,
    db: AsyncSession = Depends(get_db),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
) -> dict:
    if not body.removal_acknowledged:
        raise HTTPException(409, "Confirm that you physically removed the spool")
    since = completion_guard.mark()
    client = await _get_client(db)
    async with (
        _binding_write_lock(body.spoolman_spool_id, body.printer_id, body.ams_id, body.tray_id),
        native_return_guard(body.printer_id),
    ):
        preview = await _return_preview(db, body)
        if not preview["available"]:
            raise HTTPException(409, preview["reason"])
        if preview["fingerprint"] != body.expected_slot_fingerprint:
            raise HTTPException(409, "Printer slot changed; refresh the return preview")

        mirror = "not_applicable"
        if preview["firmware_rfid_warning"]:
            printer_client = printer_manager.get_client(body.printer_id)
            if printer_client is None:
                raise HTTPException(409, "Printer disconnected; refresh the return preview")
            try:
                await printer_client.clear_u1_spool(body.tray_id)
            except Exception:
                # A transport failure can follow an accepted command. Observe only.
                logger.warning("U1 spool clear returned an error; checking firmware", exc_info=True)
            verified = await _verify_u1_command(body.printer_id, body.tray_id, None, time.monotonic())
            if verified is None:
                return {"assignment": "unverified", "mirror": "unchanged", "location": "unchanged"}
            try:
                mirror = "saved" if await mirror_verified_native_return(db, body.printer_id, body.tray_id, body.spoolman_spool_id, verified) else "pending"
            except Exception:
                await db.rollback()
                logger.exception("U1 return verified but native mirror update failed")
                mirror = "pending"
        else:
            with completion_guard.writing(body.printer_id, since=since):
                removed = await db.execute(
                    delete(SpoolmanSlotAssignment).where(
                        SpoolmanSlotAssignment.printer_id == body.printer_id,
                        SpoolmanSlotAssignment.ams_id == body.ams_id,
                        SpoolmanSlotAssignment.tray_id == body.tray_id,
                        SpoolmanSlotAssignment.spoolman_spool_id == body.spoolman_spool_id,
                    )
                )
                if removed.rowcount != 1:
                    await db.rollback()
                    raise HTTPException(409, "Slot assignment changed; refresh the return preview")
                await db.commit()

        location = "disabled"
        if preview["location_enabled"]:
            location = "deferred"
            if mirror != "pending":
                external_tray = body.tray_id if body.ams_id == SPOOLMAN_EXTERNAL_AMS_ID else None
                result = await reconcile_spool_locations(
                    db, client, {body.spoolman_spool_id}, cached_only=True, returned_from=(body.printer_id, external_tray)
                )
                location = result.get(body.spoolman_spool_id, "deferred")
        return {"assignment": "removed", "mirror": mirror, "location": location}


@router.delete("/slot-assignments/{spoolman_spool_id}")
async def unassign_spoolman_slot(
    spoolman_spool_id: int = Path(..., gt=0),
    db: AsyncSession = Depends(get_db),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
) -> dict:
    """Remove the local slot assignment for a Spoolman spool.

    Location synchronization is best-effort for printers that opted in.
    """
    since = completion_guard.mark()
    client = await _get_client(db)

    async with _confirmed_spool_locks.setdefault(spoolman_spool_id, asyncio.Lock()), AsyncExitStack() as stack:
        keys = (
            await db.execute(
                select(SpoolmanSlotAssignment.printer_id, SpoolmanSlotAssignment.ams_id, SpoolmanSlotAssignment.tray_id)
                .where(SpoolmanSlotAssignment.spoolman_spool_id == spoolman_spool_id)
                .order_by(SpoolmanSlotAssignment.printer_id, SpoolmanSlotAssignment.ams_id, SpoolmanSlotAssignment.tray_id)
            )
        ).all()
        for key in keys:
            await stack.enter_async_context(_confirmed_slot_locks.setdefault(tuple(key), asyncio.Lock()))
        with completion_guard.writing(*{key[0] for key in keys}, since=since):
            try:
                await db.execute(
                    delete(SpoolmanSlotAssignment).where(SpoolmanSlotAssignment.spoolman_spool_id == spoolman_spool_id)
                )
                await db.commit()
            except Exception as exc:
                await db.rollback()
                logger.error("Failed to delete slot assignment: %s", exc)
                raise HTTPException(status_code=500, detail="Failed to remove slot assignment") from exc

        await reconcile_spool_locations(db, client, {spoolman_spool_id})

    # Fetch the spool from Spoolman to return in InventorySpool format.
    # If the spool no longer exists in Spoolman, the local unassignment still succeeded.
    try:
        async with _translate_spoolman_errors():
            spool = await client.get_spool(spoolman_spool_id)
        return _map_spoolman_spool(spool)
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
        # Spool no longer exists in Spoolman; unassignment still succeeded.
        return {"id": spoolman_spool_id}


@router.get("/slot-assignments")
async def get_spoolman_slot_assignment(
    printer_id: int = Query(..., gt=0),
    ams_id: int = Query(..., ge=0, le=255),
    tray_id: int = Query(..., ge=0, le=3),
    db: AsyncSession = Depends(get_db),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_READ),
) -> dict | None:
    """Return the Spoolman spool assigned to a specific printer slot, or null if unassigned."""
    _validate_spoolman_slot_shape(ams_id, tray_id)

    client = await _get_client(db)
    result = await db.execute(select(Printer).where(Printer.id == printer_id))
    printer = result.scalar_one_or_none()
    if not printer:
        raise HTTPException(status_code=404, detail="Printer not found")

    slot_result = await db.execute(
        select(SpoolmanSlotAssignment).where(
            SpoolmanSlotAssignment.printer_id == printer_id,
            SpoolmanSlotAssignment.ams_id == ams_id,
            SpoolmanSlotAssignment.tray_id == tray_id,
        )
    )
    slot = slot_result.scalar_one_or_none()
    if not slot:
        return None

    try:
        async with _translate_spoolman_errors():
            spool = await client.get_spool(slot.spoolman_spool_id)
        return _map_spoolman_spool(spool)
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
        # Spool deleted in Spoolman — clean up stale assignment.
        # Include spoolman_spool_id in WHERE to avoid a TOCTOU race where a
        # concurrent re-assign changed the slot to a different spool between
        # the GET and this DELETE.
        try:
            await db.execute(
                delete(SpoolmanSlotAssignment).where(
                    SpoolmanSlotAssignment.id == slot.id,
                    SpoolmanSlotAssignment.spoolman_spool_id == slot.spoolman_spool_id,
                )
            )
            await db.commit()
        except Exception as cleanup_exc:
            await db.rollback()
            logger.warning(
                "Failed to remove stale slot assignment for spool %s: %s",
                slot.spoolman_spool_id,
                cleanup_exc,
            )
        return None


def _k_profile_to_dict(p: SpoolmanKProfile) -> dict:
    """Manually map SpoolmanKProfile → SpoolKProfileResponse-compatible dict."""
    return {
        "id": p.id,
        "spool_id": p.spoolman_spool_id,
        "printer_id": p.printer_id,
        "extruder": p.extruder,
        "nozzle_diameter": p.nozzle_diameter,
        "nozzle_type": p.nozzle_type,
        "k_value": p.k_value,
        "name": p.name,
        "cali_idx": p.cali_idx,
        "setting_id": p.setting_id,
        "created_at": p.created_at,
    }


def _normalize_filament(raw: dict) -> NormalizedFilament | None:
    """Normalise a raw Spoolman filament dict for the frontend catalog picker.

    Returns None for entries with missing/zero IDs — those are malformed and
    must be filtered out before returning to the client.
    weight=0 is collapsed to None — 0g is not a valid filament weight.
    """
    filament_id = _safe_int(raw.get("id"), 0)
    if filament_id <= 0:
        logger.warning("Skipping Spoolman filament with missing or invalid id: %r", raw.get("name"))
        return None
    vendor = raw.get("vendor") or {}
    vendor_ref: NormalizedVendorRef | None = None
    if vendor:
        vendor_id = _safe_int(vendor.get("id"), 0)
        if vendor_id <= 0:
            logger.warning("Spoolman filament %d has vendor without valid id — vendor omitted", filament_id)
        else:
            vendor_ref = {"id": vendor_id, "name": str(vendor.get("name") or "").strip() or "Unknown"}
    return NormalizedFilament(
        id=filament_id,
        name=str(raw.get("name") or ""),
        material=raw.get("material") or None,
        color_hex=raw.get("color_hex") or None,
        color_name=raw.get("color_name") or None,
        weight=_safe_int(raw.get("weight"), 0) or None,  # 0g is not a valid weight
        spool_weight=_safe_optional_float(raw.get("spool_weight")),
        vendor=vendor_ref,
    )


@router.get("/filaments")
async def list_spoolman_filaments(
    db: AsyncSession = Depends(get_db),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_READ),
) -> list[NormalizedFilament]:
    """Return all filaments from Spoolman, normalised for the frontend catalog picker."""
    client = await _get_client(db)
    async with _translate_spoolman_errors():
        raw_filaments = await client.get_filaments()
    if not isinstance(raw_filaments, list):
        logger.warning("Spoolman get_filaments() returned non-list type: %s", type(raw_filaments).__name__)
        return []
    return [f for raw in raw_filaments if (f := _normalize_filament(raw)) is not None]


@router.patch("/filaments/{filament_id}")
async def patch_spoolman_filament(
    *,
    filament_id: int = Path(..., gt=0),
    body: SpoolmanFilamentPatch = Body(...),
    db: AsyncSession = Depends(get_db),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
) -> NormalizedFilament:
    """Update a Spoolman filament's name and/or spool_weight.

    When spool_weight changes, Option A (keep_existing_spools=True) stamps the old
    weight onto spools currently inheriting it (spool.spool_weight is None) so their
    tare calculations are unaffected by the filament change.
    Option B (keep_existing_spools=False, the default): when spool_weight is a
    concrete value, stamps it onto every affected spool explicitly; when spool_weight
    is null, clears per-spool overrides so spools fall back to the filament value.
    """
    client = await _get_client(db)

    async with _translate_spoolman_errors():
        current = await client.get_filament(filament_id)

    patch_data = {k: v for k, v in body.model_dump(exclude_unset=True).items() if k != "keep_existing_spools"}
    if not patch_data:
        normalized = _normalize_filament(current)
        if normalized is None:
            raise HTTPException(status_code=404, detail="Filament not found")
        return normalized

    async with _translate_spoolman_errors():
        updated = await client.patch_filament(filament_id, patch_data)

    if "spool_weight" in body.model_fields_set:
        async with _translate_spoolman_errors():
            all_spools = await client.get_all_spools()
        affected_spools = [s for s in all_spools if (s.get("filament") or {}).get("id") == filament_id]

        if affected_spools:
            if body.keep_existing_spools:
                old_weight = _safe_optional_float(current.get("spool_weight"))
                if old_weight is not None:
                    spools_to_fix = [s for s in affected_spools if s.get("spool_weight") is None]
                    if spools_to_fix:
                        async with _translate_spoolman_errors():
                            results = await asyncio.gather(
                                *(
                                    client.update_spool_full(spool_id=s["id"], spool_weight=old_weight)
                                    for s in spools_to_fix
                                ),
                                return_exceptions=True,
                            )
                        _raise_if_partial_failure(spools_to_fix, results, "spool_weight stamp (option A)")
            else:
                new_weight = body.spool_weight
                if new_weight is not None:
                    # Stamp the new weight onto every spool of this filament type so
                    # each spool carries the value explicitly rather than inheriting.
                    async with _translate_spoolman_errors():
                        results = await asyncio.gather(
                            *(
                                client.update_spool_full(spool_id=s["id"], spool_weight=new_weight)
                                for s in affected_spools
                            ),
                            return_exceptions=True,
                        )
                    _raise_if_partial_failure(affected_spools, results, "spool_weight stamp (option B)")
                else:
                    # Filament weight is being cleared — remove any per-spool override
                    # so spools fall back to whatever the filament now provides.
                    spools_to_clear = [s for s in affected_spools if s.get("spool_weight") is not None]
                    if spools_to_clear:
                        async with _translate_spoolman_errors():
                            results = await asyncio.gather(
                                *(
                                    client.update_spool_full(spool_id=s["id"], clear_spool_weight=True)
                                    for s in spools_to_clear
                                ),
                                return_exceptions=True,
                            )
                        _raise_if_partial_failure(spools_to_clear, results, "spool_weight clear (option B null)")

    normalized = _normalize_filament(updated)
    if normalized is None:
        raise HTTPException(status_code=502, detail="Spoolman returned malformed filament data")
    return normalized


@router.get("/spools/{spool_id}/k-profiles")
async def get_spoolman_k_profiles(
    spool_id: int = Path(..., gt=0),
    db: AsyncSession = Depends(get_db),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_READ),
) -> list[dict]:
    """Return all local K-value calibration profiles for a Spoolman spool."""
    await _get_client(db)
    result = await db.execute(select(SpoolmanKProfile).where(SpoolmanKProfile.spoolman_spool_id == spool_id))
    profiles = result.scalars().all()
    return [_k_profile_to_dict(p) for p in profiles]


@router.put("/spools/{spool_id}/k-profiles")
async def save_spoolman_k_profiles(
    spool_id: int = Path(..., gt=0),
    profiles: list[SpoolKProfileBase] = Body(...),
    db: AsyncSession = Depends(get_db),
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
) -> list[dict]:
    """Replace all K-value calibration profiles for a Spoolman spool."""
    client = await _get_client(db)
    async with _translate_spoolman_errors():
        await client.get_spool(spool_id)

    saved: list[SpoolmanKProfile] = []
    try:
        await db.execute(delete(SpoolmanKProfile).where(SpoolmanKProfile.spoolman_spool_id == spool_id))
        for profile in profiles:
            obj = SpoolmanKProfile(
                spoolman_spool_id=spool_id,
                printer_id=profile.printer_id,
                extruder=profile.extruder,
                nozzle_diameter=profile.nozzle_diameter,
                nozzle_type=profile.nozzle_type,
                k_value=profile.k_value,
                name=profile.name,
                cali_idx=profile.cali_idx,
                setting_id=profile.setting_id,
            )
            db.add(obj)
            saved.append(obj)
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(422, "Duplicate or invalid K-profile (check printer_id and nozzle uniqueness)") from exc
    except Exception as exc:
        await db.rollback()
        logger.error("K-profile save for spool %d failed: %s", spool_id, exc)
        raise HTTPException(500, "Failed to save K-profiles") from exc

    for obj in saved:
        await db.refresh(obj)

    return [_k_profile_to_dict(p) for p in saved]
