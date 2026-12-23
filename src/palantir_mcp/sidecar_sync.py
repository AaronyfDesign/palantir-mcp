"""D4 write -> bounded wait -> one menu dispatch -> independent SDK/file evidence.

Never treats ExifTool as a catalog reader, or SDK equality as a cleared GUI badge.
No photo selection, launch, activation, dialog confirmation or dispatch retry.
"""

import hashlib
import re
import sys
from contextlib import ExitStack
from pathlib import Path
from threading import Lock
from time import monotonic

import anyio

from . import reread
from .audit import request_id
from .bridge import SIDECAR_KEYS, BridgeClient, sidecar_snapshot
from .catalog import RAW_SIDECAR_SUFFIXES, Catalog
from .curves import (
    CURVE_NAME,
    CURVES,
    CurveError,
    reload_curve,
    reload_sdk_curve,
    reload_xmp_curve,
    scope_equal,
    scope_number,
)
from .curves import equal_value as equal_value  # Public D31 compatibility re-export.
from .exiftool import DEVELOP_TAGS, ExifTool
from .params import finite
from .settings import Level
from .writes import read_snapshot, revision
from .xmp import CRS, parse_xmp

MANUAL = ('侧载已写入；请手动执行「元数据→从文件读取元数据」，并核对 LR。'
          '勿重新应用方案。')
# D31 field-level reload-scope classification (2026-11-25, offline delivery).
# A rich LR 15 sidecar field is whitelisted for whole-file reload comparison
# only where the XMP and SDK representations are provably bijective under the
# existing 1e-6 numeric tolerance (exact equality for rich text);
# proven equality makes the reload a no-op for that field. Everything not
# classified here stays conservatively rejected. Per-field rationale
# (semantics / reread side effect / write-back path):
# - ToneCurvePV2012[Red|Green|Blue]: an ordered point list. The XMP sidecar
#   carries crs:<name>><rdf:Seq><rdf:li>"x, y"</rdf:li>...</rdf:Seq> text
#   points; the SDK carries one flat finite numeric array. The N<->2N mapping
#   is total and injective in both directions, so equal point lists prove a
#   no-op reload. Malformed shapes (nested li, arity != 2, non-decimal text,
#   extra attributes, odd SDK length, bools, non-finite) are unmappable and
#   rejected. Look-internal curves are never compared because Look itself is
#   rejected below; layers are never merged (F4 constraint).
# - Perspective{Upright,Vertical,Horizontal,Rotate,Aspect,Scale,X,Y}: plain
#   numeric scalars in both representations. They reuse the exact scalar
#   semantics of the whitelisted sliders (equal_value): no container or
#   sentinel ambiguity, and a proven-equal scalar is a no-op on reread. The
#   XMP spelling must be a strict ASCII decimal (same grammar ExifTool
#   develop reads enforce); the SDK value must be a finite non-bool number.
# - ToneCurveName2012: a plain text scalar; exact string equality proves a
#   no-op. It is never used to infer curve data; curve payloads are compared
#   independently by their own adapter.
# - crs:Look: a deep rdf:Description resource (Name/Amount/UUID/support flags,
#   Alt-language Group, version-dependent Parameters hierarchy incl. nested
#   curves). SDK completeness over Look subfields and Alt/lang flattening are
#   unproven offline; one silently omitted subfield would let a differing Look
#   appear equal and be reloaded undetected -> rejected.
# - crs:PointColors: the SDK {} shape coexists with a 19x"-1.000000" sentinel
#   sequence in the XMP; empty/sentinel/missing equivalence and non-empty SDK
#   shapes are unproven -> rejected.
# - crs:ColorVariance: an XMP sequence was observed but no verified SDK field
#   or semantics exist for it -> rejected.
# - Every other unknown or structured field (crop, masks, keywords, unclassified
#   CRS scalars): unchanged blanket rejection. New fields must be classified
#   individually with this same evidence standard before entering a production
#   allowlist (NUMERIC or RICH_FIELDS).
RICH_NUMBERS = frozenset({"PerspectiveUpright", "PerspectiveVertical",
                          "PerspectiveHorizontal", "PerspectiveRotate",
                          "PerspectiveAspect", "PerspectiveScale",
                          "PerspectiveX", "PerspectiveY"})
RICH_TEXTS = frozenset({CURVE_NAME})
# Manual perspective sliders are ordinary editable NUMERIC parameters. Keep
# their strict reload adapters in RICH_NUMBERS, but expose only fields outside
# DEVELOP_TAGS in the separate rich-field production classification.
RICH_FIELDS = CURVES | RICH_TEXTS | (RICH_NUMBERS - set(DEVELOP_TAGS.values()))
# Serialize D4 locally before taking the shared per-user reread lease. The lease
# also excludes M3 and other MCP processes; Lightroom itself does not honor it.
_SERIAL = Lock()
NUMERIC = set(DEVELOP_TAGS.values()) - {"WhiteBalance", "ProcessVersion", CURVE_NAME} - CURVES


class SyncFailure(Exception):
    pass


def _scope_reject():
    """A fresh unmappable-representation failure every time (no shared instance)."""
    raise SyncFailure("unverifiable_reload_scope")


def state_key(value):
    """JSON-typed equality: numeric 0 and 0.0 agree; bool and 0 never do."""
    if finite(value):
        return ("number", value)
    if isinstance(value, dict):
        return ("object", tuple(sorted((k, state_key(v)) for k, v in value.items())))
    if isinstance(value, list):
        return ("array", tuple(state_key(v) for v in value))
    return (type(value).__name__, value)


def _scope_numbers(text):
    try:
        return scope_number(text)
    except CurveError as exc:
        raise SyncFailure("unverifiable_reload_scope") from exc


def xmp_curve(name, value):
    """D31 compatibility wrapper, including an explicitly empty Seq."""
    try:
        return reload_xmp_curve(name, value)
    except CurveError as exc:
        raise SyncFailure("unverifiable_reload_scope") from exc


def sdk_curve(value):
    """Compatibility wrapper over the single shared SDK representation adapter."""
    try:
        return reload_sdk_curve(value)
    except CurveError as exc:
        raise SyncFailure("unverifiable_reload_scope") from exc


def xmp_rich_scalar(name, value):
    """XMP side of a whitelisted rich scalar; strict, never inferred."""
    if not isinstance(name, str):
        _scope_reject()
    if name in RICH_NUMBERS:
        _scope_numbers(value)
    elif name not in RICH_TEXTS or not isinstance(value, str):
        _scope_reject()
    return value


def sdk_rich_scalar(name, value):
    """SDK side of a whitelisted rich scalar; numbers are never bools."""
    if not isinstance(name, str):
        _scope_reject()
    if name in RICH_NUMBERS:
        if not finite(value):  # finite() already excludes bool
            _scope_reject()
    elif name not in RICH_TEXTS or not isinstance(value, str):
        _scope_reject()
    return value


def reload_scope(raw, document, sdk, receipt):
    """Fail closed for whole-file reload semantics we cannot compare losslessly.

    An XMP backup does not preserve unsaved catalog edits. Unknown/structured CRS,
    unrelated metadata and SDK fields absent from the XMP are NOT assumed safe.
    D31 adds a field-level classification: fields are compared only where the
    XMP and SDK representations are provably bijective. Top-level tone curves,
    PerspectiveUpright and ToneCurveName2012 use RICH_FIELDS; editable manual
    perspective sliders use NUMERIC with the same strict grammar.
    crs:Look, PointColors, ColorVariance and every unclassified field keep the
    conservative rejection (docs/d4-sidecar-sync-validation.md). Rich fields
    absent from either side are never defaulted; adapters fail closed.
    """
    allowed = set(DEVELOP_TAGS.values()) | RICH_FIELDS
    if (raw.keys() - allowed or sdk.keys() - allowed
            or any(not p["name"].startswith("{" + CRS + "}")
                   for d in document["descriptions"] for p in d["properties"])
            or any(isinstance(v, (dict, list)) for k, v in (*raw.items(), *sdk.items())
                   if k not in CURVES)
            or raw.keys() != sdk.keys()):
        raise SyncFailure("unverifiable_reload_scope")
    expected = dict(raw)
    observed = dict(sdk)
    # Newly listed scalars are verifiable, not arbitrary text/containers. Keep
    # the XMP grammar and SDK finite-number contract even for unchanged fields.
    for name in NUMERIC & expected.keys():
        if not isinstance(expected[name], str) or not finite(observed[name]):
            _scope_reject()
        _scope_numbers(expected[name])
    for name in RICH_FIELDS & expected.keys():
        expected[name] = (xmp_curve(name, expected[name]) if name in CURVES
                          else xmp_rich_scalar(name, expected[name]))
    for name in RICH_FIELDS & observed.keys():
        observed[name] = (sdk_curve(observed[name]) if name in CURVES
                          else sdk_rich_scalar(name, observed[name]))
    # MCP patch/restore authorizes its changed file fields only. The current
    # catalog must still match the pre-write value, not an unrelated newer edit.
    before, after = receipt.get("before", {}), receipt.get("after", {})
    for key in after:
        if key not in before:
            continue
        # Validate both receipt spellings before equality can skip an unchanged
        # field or substitute a pre-write value. Receipts cannot relax the grammar.
        old, new = before[key], after[key]
        if key in NUMERIC or key in RICH_NUMBERS:
            _scope_numbers(old)
            _scope_numbers(new)
        if key in RICH_TEXTS:
            old = xmp_rich_scalar(key, old)
            new = xmp_rich_scalar(key, new)
        elif key in CURVES:
            try:
                old, new = reload_curve(key, old), reload_curve(key, new)
            except CurveError as exc:
                raise SyncFailure("unverifiable_reload_scope") from exc
        if not scope_equal(key, old, new):
            if key not in expected or not scope_equal(key, expected[key], new):
                _scope_reject()  # A receipt cannot authorize different current file bytes.
            expected[key] = old
    for key in expected.keys() | observed.keys():
        if (key not in expected or key not in observed
                or not scope_equal(key, expected[key], observed[key])):
            raise SyncFailure("catalog_sidecar_conflict_outside_write")


class SidecarSynchronizer:
    def __init__(self, settings, writer):
        self.settings, self.writer = settings, writer
        self.catalog = Catalog(settings)

    def record(self, payload):
        self.writer.audit.append({"event": "sidecar/sync", "request_id": request_id.get(),
                                  "level": self.settings.level.value, **payload})

    def targets(self, writes):
        """Bind each committed XMP to exactly one RAW; never infer the LR selection."""
        targets = {}
        for item in writes:
            if Path(item["path"]).is_symlink():
                raise SyncFailure("unsafe_sidecar")
            sidecar = self.writer.policy.writable_sidecar(item["path"])
            photo_path = item.get("photo_path")
            if photo_path is None:
                matches = []
                for candidate in self.catalog.entries(sidecar.parent):
                    if candidate.suffix.lower() in RAW_SIDECAR_SUFFIXES:
                        photo = self.catalog.photo(str(candidate))
                        if (photo["sidecar"]["exists"]
                                and Path(photo["sidecar"]["path"]).samefile(sidecar)):
                            matches.append(candidate)
                if len(matches) != 1:
                    raise SyncFailure("raw_target_ambiguous_or_unsupported")
                photo_path = str(matches[0])
            if Path(photo_path).is_symlink():
                raise SyncFailure("unsafe_photo")
            path = self.catalog.policy.check(photo_path, RAW_SIDECAR_SUFFIXES)
            if path.stat().st_nlink != 1:
                raise SyncFailure("unsafe_photo")
            photo = self.catalog.photo(str(path))
            if not Path(photo["sidecar"]["path"]).samefile(sidecar):
                raise SyncFailure("sidecar_target_mismatch")
            if str(path) in targets:
                raise SyncFailure("duplicate_target")
            targets[str(path)] = {**item, "sidecar": sidecar}
        return targets

    async def sync_plugin(self, path, sidecar_md5, *, expected_context=None, started=None):
        # This route is deliberately not a second file writer. MD5 binds the Lua
        # committed bytes; it is not authentication or a substitute for allow-root.
        if (not isinstance(path, str) or not isinstance(sidecar_md5, str)
                or not re.fullmatch(r"[0-9a-f]{32}", sidecar_md5)):
            raise ValueError("invalid sidecar sync notification")
        started = monotonic() if started is None else started
        # Reuse the ingress envelope validator without making transport a module
        # import dependency (transport itself imports this module).
        from .transport import checked_sync_context
        checked_sync_context(expected_context)
        try:
            photo = self.catalog.photo(path)
            writes = [{"path": photo["sidecar"]["path"], "photo_path": path,
                       "sidecar_md5": sidecar_md5, "expected_context": expected_context}]
        except (OSError, ValueError):
            return {"status": "manual_sync_required", "reason": "invalid_target",
                    "completed": False, "dispatched": False, "catalog_verified": False,
                    "sidecar_verified": False, "message": MANUAL}
        return await self.sync(writes, started=started)

    async def sync(self, writes, *, started=None):
        started = monotonic() if started is None else started
        deadline = started + 60.0
        result = {"status": "manual_sync_required", "completed": False,
                  "dispatched": False, "catalog_verified": False,
                  "sidecar_verified": False, "gui_verified": False,
                  "conflict_observed_seconds": None, "conflict_cleared_seconds": None,
                  "message": MANUAL, "observations": []}
        acquired = False
        coordination = ExitStack()

        def remaining():
            seconds = deadline - monotonic()
            if seconds <= 0:
                raise SyncFailure("deadline_exceeded")
            return seconds

        async def work(fn, *args, preserve_outcome=False):
            def execute():
                reread.checkpoint()
                remaining()  # Recheck AFTER thread-pool queueing, before any side effect.
                return fn(*args)
            if preserve_outcome:
                # Do not discard an already returned dispatch result at the deadline.
                # The worker itself enforces the absolute deadline before dispatch.
                value = await anyio.to_thread.run_sync(execute)
            else:
                with anyio.fail_after(remaining()):
                    value = await anyio.to_thread.run_sync(execute)
                remaining()
            return value

        async def channel(probe):
            # Delegate only this worker, not arbitrary tasks inheriting our context.
            # Both budgets are enforced inside run_channel, including compile time.
            return await work(reread.reread_worker(lambda: reread.run_channel(
                probe, min(10.0, remaining()), deadline=deadline)), preserve_outcome=not probe)

        def ensure_files(targets):
            for item in targets.values():
                path = self.writer.policy.writable_sidecar(str(item["sidecar"]))
                data, _ = read_snapshot(path, self.settings.max_xmp_bytes)
                if ("after_revision" in item and revision(data) != item["after_revision"]
                        or "sidecar_md5" in item
                        and hashlib.md5(data).hexdigest() != item["sidecar_md5"]):
                    raise SyncFailure("sidecar_changed")
                if "bound_revision" in item and revision(data) != item["bound_revision"]:
                    raise SyncFailure("sidecar_changed")
                item["bound_revision"] = revision(data)
                item["raw"] = self.writer.raw_params(data, path)
                item["document"] = parse_xmp(data, path, self.settings.max_xmp_bytes)

        async def observe(targets):
            with anyio.fail_after(remaining()):
                value = await BridgeClient(self.settings).call(
                    "sidecar_snapshot", path=next(iter(targets)))
            if not isinstance(value, dict) or value.get("ok") is not True:
                code = value.get("code") if isinstance(value, dict) else None
                raise SyncFailure(code if code in {"bridge_unavailable", "bridge_timeout",
                                  "busy", "snapshot_unstable", "target_mismatch", "protected_photo"}
                                  else "sdk_observation_unavailable")
            if value.get("durable") is False or "observed_result" in value:
                raise SyncFailure("sdk_observation_unavailable")
            sidecar_snapshot({k: value[k] for k in SIDECAR_KEYS}, next(iter(targets)),
                             value["instance_id"], self.catalog.policy)
            photos = {str(Path(p["path"]).resolve()): p for p in value["photos"]}
            if photos.keys() != targets.keys():
                raise SyncFailure("selection_mismatch")
            result["observations"].append({"seconds": round(monotonic() - started, 3),
                "metadata_status": {path: p["metadata_status"] for path, p in photos.items()}})
            return value, photos

        def settings_identity(photos):
            return state_key({p: v["settings"] for p, v in photos.items()})

        def identity(value, photos):
            return (value["instance_id"], value["primary_photo_id"],
                    sorted((path, p["catalog_id"], p["photo_id"]) for path, p in photos.items()))

        async def independent(targets):
            verified = {}
            for path, item in targets.items():
                engine = ExifTool(self.settings.exiftool, min(5.0, remaining()))
                actual = await work(engine.develop, item["sidecar"])
                expected = {k: xmp_curve(k, v) if k in CURVES else v
                            for k, v in item["raw"].items() if k in DEVELOP_TAGS.values()}
                if actual.keys() != expected.keys() or any(
                        not scope_equal(k, actual[k], v) for k, v in expected.items()):
                    raise SyncFailure("exiftool_mismatch")
                if not (actual.keys() & (NUMERIC | CURVES)):
                    raise SyncFailure("no_verifiable_parameters")
                verified[path] = actual
            await work(ensure_files, targets)
            return verified

        try:
            if not writes:
                result.update(status="unchanged", reason="no_file_change",
                              message="侧载无变化；未派发重读。")
                return result
            if not self.settings.auto_reread:
                result.update(status="disabled", reason="auto_reread_disabled")
                return result
            if self.settings.level == Level.READ or not self.settings.allow_roots:
                raise SyncFailure("permission_required")
            if sys.platform != "darwin":
                raise SyncFailure("macos_required")
            if not 1 <= len(writes) <= 100:
                raise SyncFailure("invalid_batch")
            acquired = _SERIAL.acquire(blocking=False)
            if not acquired:
                raise SyncFailure("sync_busy")
            try:
                coordination.enter_context(reread.reread_lease())
            except reread.RereadCoordinationError as exc:
                raise SyncFailure("sync_busy" if str(exc) == "reread_busy" else str(exc)) from exc
            targets = await work(self.targets, writes)
            with ExitStack() as stack:
                for path in sorted(item["sidecar"] for item in targets.values()):
                    stack.enter_context(self.writer.locked(path, blocking=False))
                await work(ensure_files, targets)
                # Independent file evidence is required BEFORE the only side effect.
                await independent(targets)
                first, before = await observe(targets)
                bound = identity(first, before)
                original_settings = settings_identity(before)
                for path, item in targets.items():
                    context = item.get("expected_context")
                    if context is not None and state_key(context) != state_key({
                            k: before[path][k] for k in ("catalog_id", "photo_id", "settings")}):
                        raise SyncFailure("expected_context_changed")
                    reload_scope(item["raw"], item["document"], before[path]["settings"], item)
                await work(self.record, {"status": "prepared", "paths": list(targets),
                             "revisions": {p: t["bound_revision"] for p, t in targets.items()},
                             "delay_seconds": self.settings.reread_delay})
                # Poll SDK state during a calibrated-by-operator settling delay. Raw
                # metadataStatus strings are evidence only: no invented enum/icon mapping.
                settle_until = monotonic() + self.settings.reread_delay
                while monotonic() < settle_until:
                    await anyio.sleep(min(self.settings.reread_poll, settle_until - monotonic(),
                                          remaining()))
                    current, photos = await observe(targets)
                    if identity(current, photos) != bound:
                        raise SyncFailure("selection_changed")
                    if settings_identity(photos) != original_settings:
                        raise SyncFailure("catalog_changed_before_dispatch")
                probe = await channel(True)
                if probe.get("ready_to_trigger") is not True:
                    raise SyncFailure(probe.get("reason", "menu_not_ready"))
                # Durable intent may block on fsync: write it BEFORE the final
                # identity/file guards, not between those guards and the menu.
                await work(self.record, {"status": "dispatch_intent", "paths": list(targets),
                                        "catalog_before": {p: v["settings"]
                                                           for p, v in before.items()},
                                        "selection": bound})
                # Recheck after both the yielding probe and durable audit.
                current, photos = await observe(targets)
                if identity(current, photos) != bound:
                    raise SyncFailure("selection_changed")
                if settings_identity(photos) != original_settings:
                    raise SyncFailure("catalog_changed_before_dispatch")
                await work(ensure_files, targets)
                result["dispatch_attempted"] = True
                result["dispatch_outcome"] = "unknown"
                sent = await channel(False)  # Exactly once, including unknown outcomes.
                result["dispatch_outcome"] = sent.get("status", "unknown_outcome")
                result["dispatch_seconds"] = round(monotonic() - started, 3)
                if sent.get("status") != "dispatched":
                    raise SyncFailure(sent.get("reason", "dispatch_unconfirmed"))
                result["dispatched"] = True
                remaining()
                consistent = 0
                while True:
                    await anyio.sleep(min(self.settings.reread_poll, remaining()))
                    current, photos = await observe(targets)
                    if identity(current, photos) != bound:
                        raise SyncFailure("selection_changed")
                    actual = await independent(targets)
                    mismatches = {path: {k: {"sidecar": v,
                                             "catalog": photos[path]["settings"].get(k)}
                                        for k, v in fields.items()
                                        if k != "ProcessVersion" and not scope_equal(
                                            k, photos[path]["settings"].get(k), v)}
                                  for path, fields in actual.items()}
                    result["mismatches"] = {p: v for p, v in mismatches.items() if v}
                    result["sidecar_verified"] = True
                    probe = await channel(True)
                    if probe.get("ready_to_trigger") is not True:
                        raise SyncFailure(probe.get("reason", "modal_or_menu_not_ready"))
                    await work(ensure_files, targets)
                    consistent = consistent + 1 if not result["mismatches"] else 0
                    if consistent >= 2:
                        # The last menu probe yields: refresh SDK and file identities
                        # rather than certifying stale evidence from before the probe.
                        final, final_photos = await observe(targets)
                        if identity(final, final_photos) != bound:
                            raise SyncFailure("selection_changed")
                        if settings_identity(final_photos) != settings_identity(photos):
                            raise SyncFailure("catalog_changed_after_readback")
                        await work(ensure_files, targets)
                        result["verified_fields"] = {p: sorted(v.keys() - {"ProcessVersion"})
                                                     for p, v in actual.items()}
                        result.update(status="parameters_verified", catalog_verified=True,
                                      reason="gui_confirmation_pending",
                                      message="侧载与 LR 目录参数核验一致；"
                                              "冲突图标及 Develop 界面仍需台前核对。")
                        break
        except Exception as exc:
            result["reason"] = (str(exc) if isinstance(exc, SyncFailure) else
                                "deadline_exceeded" if isinstance(exc, TimeoutError)
                                else "sync_failed")
            result["error_type"] = type(exc).__name__
        except BaseException:
            result["reason"] = "cancelled"
            raise
        finally:
            try:
                coordination.close()
            finally:
                if acquired:
                    _SERIAL.release()
            result["elapsed_seconds"] = round(monotonic() - started, 3)
            result["evidence_elapsed_seconds"] = result["elapsed_seconds"]
            try:
                # A dispatched operation must retain an audit even during cancellation.
                # fsync is not safely abortable; report evidence time separately.
                with anyio.CancelScope(shield=True):
                    await anyio.to_thread.run_sync(self.record, result)
            except OSError:
                result.update(status="manual_sync_required", reason="completion_audit_failed",
                              message=MANUAL, catalog_verified=False)
            result["elapsed_seconds"] = round(monotonic() - started, 3)
        return result
