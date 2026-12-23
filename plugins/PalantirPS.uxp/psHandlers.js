/**
 * PalantirPS UXP action handlers: read observation + non-destructive modal writes.
 */

"use strict";

const {
  computeLayerDigest,
  buildAdjustmentCreateDescriptors,
  buildAdjustmentUpdateDescriptors,
  buildAcrFilterDescriptors,
  buildSelectionDescriptors,
  buildMaskDescriptors,
  buildBlendIfDescriptors,
  buildSpotHealDescriptors,
  buildCanvasTransformDescriptors,
  buildHistorySnapshotDescriptors,
} = require("./descriptors.js");

const MAX_PREVIEW_BYTES = 512 * 1024;

function normalizeKind(kind) {
  if (!kind) return "unknown";
  return String(kind).replace(/^LayerKind\./i, "").toLowerCase();
}

function isAdjustmentLayer(layer) {
  const k = normalizeKind(layer.kind);
  return [
    "curves",
    "levels",
    "exposure",
    "huesaturation",
    "colorbalance",
    "selectivecolor",
    "vibrance",
    "blackandwhite",
    "photofilter",
    "brightnesscontrast",
    "solidfill",
    "gradientfill",
    "gradientmap",
    "patternfill",
    "channelmixer",
    "colorlookup",
    "invert",
    "posterize",
    "threshold",
    "gradientmap",
  ].includes(k);
}

function isSmartObjectLayer(layer) {
  return normalizeKind(layer.kind) === "smartobject";
}

function serializeLayerTree(
  layers,
  { includeHidden = true, maxDepth = 16, maskMetaById = null } = {},
  depth = 0
) {
  if (!layers || depth >= maxDepth) return [];
  const out = [];
  for (const layer of layers) {
    if (!includeHidden && !layer.visible) continue;
    const meta = maskMetaById && maskMetaById.get(layer.id);
    const hasMask = meta ? Boolean(meta.hasUserMask) : Boolean(layer.hasUserMask || layer.mask);
    const maskEnabled = meta
      ? Boolean(meta.userMaskEnabled)
      : Boolean(layer.userMaskEnabled ?? layer.hasUserMask);
    const node = {
      id: layer.id,
      name: layer.name,
      kind: normalizeKind(layer.kind),
      visible: Boolean(layer.visible),
      opacity: typeof layer.opacity === "number" ? layer.opacity : 100,
      blend_mode: layer.blendMode ? String(layer.blendMode) : "normal",
      is_background: Boolean(layer.isBackgroundLayer),
      is_smart_object: isSmartObjectLayer(layer),
      is_adjustment: isAdjustmentLayer(layer),
      locked: Boolean(layer.locked || layer.allLocked),
      has_mask: hasMask,
      mask_enabled: hasMask ? maskEnabled : false,
    };
    if (meta && hasMask) {
      if (typeof meta.userMaskDensity === "number") node.mask_density = meta.userMaskDensity;
      if (typeof meta.userMaskFeather === "number") node.mask_feather = meta.userMaskFeather;
    }
    if (layer.layers && layer.layers.length > 0 && depth + 1 < maxDepth) {
      node.children = serializeLayerTree(
        layer.layers,
        { includeHidden, maxDepth, maskMetaById },
        depth + 1
      );
    }
    out.push(node);
  }
  return out;
}

function collectLayerIds(layers, out = []) {
  if (!layers) return out;
  for (const layer of layers) {
    if (layer && typeof layer.id === "number") out.push(layer.id);
    if (layer && layer.layers && layer.layers.length > 0) {
      collectLayerIds(layer.layers, out);
    }
  }
  return out;
}

function findLayerById(layers, targetId) {
  if (!layers) return null;
  for (const layer of layers) {
    if (layer.id === targetId) return layer;
    if (layer.layers && layer.layers.length > 0) {
      const found = findLayerById(layer.layers, targetId);
      if (found) return found;
    }
  }
  return null;
}

function countLayers(nodes) {
  let n = 0;
  for (const node of nodes || []) {
    n += 1;
    if (node.children) n += countLayers(node.children);
  }
  return n;
}

function snapshotDocState(doc) {
  const tree = serializeLayerTree(doc.layers, { includeHidden: true, maxDepth: 32 });
  const digest = computeLayerDigest(tree);
  const historyStates = Array.isArray(doc.historyStates) ? doc.historyStates : [];
  const activeHistory = doc.activeHistoryState;
  let historyIndex = historyStates.length > 0 ? historyStates.length - 1 : 0;
  if (activeHistory && historyStates.length > 0) {
    const foundIdx = historyStates.findIndex(
      (s) => s === activeHistory || (s.id !== undefined && s.id === activeHistory.id)
    );
    if (foundIdx >= 0) historyIndex = foundIdx;
  }
  return {
    doc_id: doc.id,
    name: doc.title || doc.name || "Untitled",
    path: doc.path || null,
    width: doc.width,
    height: doc.height,
    resolution: doc.resolution,
    color_mode: doc.mode ? String(doc.mode) : "unknown",
    bit_depth: doc.bitsPerChannel
      ? Number(String(doc.bitsPerChannel).replace(/\D+/g, "")) || doc.bitsPerChannel
      : null,
    history_index: historyIndex,
    history_name: activeHistory ? activeHistory.name : null,
    layer_count: countLayers(tree),
    layer_digest: digest,
  };
}

function verifyExpectedState(doc, expectedState) {
  if (!expectedState) return null;
  const current = snapshotDocState(doc);
  if (expectedState.doc_id !== undefined && current.doc_id !== expectedState.doc_id) {
    return {
      ok: false,
      code: "stale_token",
      message: `活动文档已切换（期望 doc_id=${expectedState.doc_id}，当前 ${current.doc_id}）`,
      may_have_written: false,
    };
  }
  if (
    expectedState.history_index !== undefined &&
    current.history_index !== expectedState.history_index
  ) {
    return {
      ok: false,
      code: "stale_token",
      message: `文档历史状态已变化（期望 ${expectedState.history_index}，当前 ${current.history_index}），请重新 doc_info`,
      may_have_written: false,
    };
  }
  if (expectedState.layer_digest && current.layer_digest !== expectedState.layer_digest) {
    return {
      ok: false,
      code: "stale_token",
      message: "图层树已在外部被修改，请重新调用 doc_info 获取新 token",
      may_have_written: false,
    };
  }
  return null;
}

function uint8ToBase64(bytes) {
  if (typeof Buffer !== "undefined") {
    return Buffer.from(bytes).toString("base64");
  }
  let binary = "";
  for (let i = 0; i < bytes.length; i++) {
    binary += String.fromCharCode(bytes[i]);
  }
  return btoa(binary);
}

function createPSHandlers(env) {
  const { app, core, action, localFileSystem, storageFormats } = env;

  async function runBatchPlay(descriptors) {
    const results = await action.batchPlay(descriptors, {
      synchronousExecution: false,
      modalBehavior: "execute",
    });
    if (Array.isArray(results)) {
      for (const item of results) {
        if (item && item._obj === "error") {
          throw new Error(item.message || JSON.stringify(item));
        }
      }
    }
    return results;
  }

  async function queryLayerMaskMeta(doc) {
    const map = new Map();
    if (!action || typeof action.batchPlay !== "function") return map;
    const ids = collectLayerIds(doc.layers);
    if (ids.length === 0) return map;
    const descriptors = ids.map((id) => ({
      _obj: "get",
      _target: [{ _ref: "layer", _id: id }],
    }));
    try {
      const results = await action.batchPlay(descriptors, {
        synchronousExecution: false,
        modalBehavior: "execute",
      });
      if (Array.isArray(results)) {
        for (let i = 0; i < ids.length && i < results.length; i++) {
          const item = results[i];
          if (!item || item._obj === "error") continue;
          const densityRaw = item.userMaskDensity;
          const featherRaw = item.userMaskFeather;
          map.set(ids[i], {
            hasUserMask: Boolean(item.hasUserMask),
            userMaskEnabled: item.userMaskEnabled !== false,
            userMaskDensity:
              typeof densityRaw === "number"
                ? Math.round((densityRaw / 255) * 1000) / 10
                : (densityRaw && typeof densityRaw._value === "number" ? densityRaw._value : undefined),
            userMaskFeather:
              typeof featherRaw === "number"
                ? featherRaw
                : (featherRaw && typeof featherRaw._value === "number" ? featherRaw._value : undefined),
          });
        }
      }
    } catch (_ignore) {
      // Fallback to DOM properties if get batchPlay is unavailable in mock env.
    }
    return map;
  }

  async function handleRead(job) {
    const doc = app && app.activeDocument;
    if (!doc) {
      return {
        ok: false,
        code: "no_active_document",
        message: "Photoshop 当前没有打开的活动文档",
        may_have_written: false,
      };
    }
    const ops = job.ops || {};

    if (job.action === "doc_info") {
      return { ok: true, data: snapshotDocState(doc) };
    }
    if (job.action === "layer_tree") {
      const maskMetaById = await queryLayerMaskMeta(doc);
      const tree = serializeLayerTree(doc.layers, {
        includeHidden: ops.include_hidden !== false,
        maxDepth: ops.max_depth || 16,
        maskMetaById,
      });
      return {
        ok: true,
        data: {
          doc_id: doc.id,
          layer_count: countLayers(tree),
          layer_digest: computeLayerDigest(tree),
          layers: tree,
        },
      };
    }
    if (job.action === "history_list") {
      const states = (doc.historyStates || []).map((st, idx) => ({
        index: idx,
        name: st.name,
        snapshot: Boolean(st.snapshot),
        active: st === doc.activeHistoryState,
      }));
      return { ok: true, data: { doc_id: doc.id, states } };
    }
    if (job.action === "selection_info") {
      let hasSelection = false;
      let bounds = null;
      try {
        const b = doc.selection && doc.selection.bounds;
        if (b && b.right > b.left && b.bottom > b.top) {
          hasSelection = true;
          bounds = { left: b.left, top: b.top, right: b.right, bottom: b.bottom };
        }
      } catch (_err) {
        hasSelection = false;
      }
      return { ok: true, data: { doc_id: doc.id, has_selection: hasSelection, bounds } };
    }
    if (job.action === "export_preview") {
      const maxEdge = ops.max_edge || 1024;
      const quality = Math.max(1, Math.min(12, Math.round(((ops.quality || 85) / 100) * 12)));
      let tempFile = null;
      try {
        const tmpFolder = await localFileSystem.getTemporaryFolder();
        tempFile = await tmpFolder.createFile(`palantir_preview_${Date.now()}.jpg`, {
          overwrite: true,
        });
        const binaryFmt = storageFormats ? storageFormats.binary : "binary";
        let bytes = new Uint8Array(0);
        await core.executeAsModal(
          async () => {
            const dup = await doc.duplicate(`palantir_preview_tmp_${Date.now()}`);
            try {
              const longEdge = Math.max(dup.width, dup.height);
              if (longEdge > maxEdge) {
                const scale = maxEdge / longEdge;
                await dup.resizeImage(
                  Math.max(1, Math.round(dup.width * scale)),
                  Math.max(1, Math.round(dup.height * scale))
                );
              }
              const attempts = [quality, Math.min(quality, 7), Math.min(quality, 5), 3];
              const tried = new Set();
              for (const q of attempts) {
                if (tried.has(q)) continue;
                tried.add(q);
                await dup.saveAs.jpg(tempFile, { quality: q }, true);
                const arrayBuf = await tempFile.read({ format: binaryFmt });
                bytes = new Uint8Array(arrayBuf);
                if (bytes.byteLength > 0 && bytes.byteLength <= MAX_PREVIEW_BYTES) {
                  break;
                }
              }
            } finally {
              await dup.closeWithoutSaving();
            }
          },
          { commandName: "Palantír Export Preview" }
        );
        if (bytes.byteLength === 0 || bytes.byteLength > MAX_PREVIEW_BYTES) {
          return {
            ok: false,
            code: "preview_too_large",
            message: `预览图字节数 (${bytes.byteLength}) 无效或超过 512 KiB`,
            may_have_written: false,
          };
        }
        return {
          ok: true,
          data: {
            doc_id: doc.id,
            width: Math.min(doc.width, maxEdge),
            height: Math.min(doc.height, maxEdge),
            mime_type: "image/jpeg",
            byte_length: bytes.byteLength,
            base64: uint8ToBase64(bytes),
          },
        };
      } finally {
        if (tempFile && typeof tempFile.delete === "function") {
          try {
            await tempFile.delete();
          } catch (_ignore) {
            // Best-effort cleanup of temp preview file.
          }
        }
      }
    }
    return {
      ok: false,
      code: "invalid_params",
      message: `Unknown read action: ${job.action}`,
      may_have_written: false,
    };
  }

  async function handleWrite(job) {
    const doc = app && app.activeDocument;
    if (!doc) {
      return {
        ok: false,
        code: "no_active_document",
        message: "Photoshop 当前没有打开的活动文档",
        may_have_written: false,
      };
    }
    const ops = job.ops || {};
    let outcome = null;

    await core.executeAsModal(
      async (executionContext) => {
        const stale = verifyExpectedState(doc, job.expected_state);
        if (stale) {
          outcome = stale;
          return;
        }
        const beforeSnap = snapshotDocState(doc);

        if (job.action === "export_document") {
          const normalized = String(ops.output_path).replace(/\\/g, "/");
          const slashIdx = normalized.lastIndexOf("/");
          const parentPath = slashIdx > 0 ? normalized.slice(0, slashIdx) : "/";
          const fileName = normalized.slice(slashIdx + 1);
          const parentFolder = await localFileSystem.getEntryWithUrl(`file://${parentPath}`);
          const entry =
            typeof parentFolder.createFile === "function"
              ? await parentFolder.createFile(fileName, { overwrite: Boolean(ops.overwrite) })
              : await localFileSystem.getEntryWithUrl(`file://${normalized}`);
          const quality12 = Math.max(1, Math.min(12, Math.round(((ops.quality || 92) / 100) * 12)));
          if (ops.format === "psd") {
            await doc.saveAs.psd(entry, { embedColorProfile: ops.embed_profile !== false }, true);
          } else if (ops.format === "jpeg") {
            await doc.saveAs.jpg(
              entry,
              { quality: quality12, embedColorProfile: ops.embed_profile !== false },
              true
            );
          } else if (ops.format === "png") {
            await doc.saveAs.png(entry, {}, true);
          } else if (ops.format === "tiff") {
            if (typeof doc.saveAs.tiff === "function") {
              await doc.saveAs.tiff(entry, { embedColorProfile: ops.embed_profile !== false }, true);
            } else {
              const token = await localFileSystem.createSessionToken(entry);
              await runBatchPlay([
                {
                  _obj: "save",
                  as: {
                    _obj: "TIFF",
                    byteOrder: { _enum: "platform", _value: "IBMPC" },
                    imageCompression: { _enum: "TIFFEncoding", _value: "TIFFLZW" },
                    layerCompression: { _enum: "encoding", _value: "RLE" },
                  },
                  in: { _path: token, _kind: "local" },
                  copy: true,
                  embedProfiles: ops.embed_profile !== false,
                  lowerCase: true,
                },
              ]);
            }
          }
          const verified = typeof entry.isFile === "boolean" ? entry.isFile : true;
          outcome = {
            ok: verified,
            readback_verified: verified,
            may_have_written: true,
            data: { output_path: ops.output_path, format: ops.format },
          };
          return;
        }

        const hostControl = executionContext && executionContext.hostControl;
        let suspensionID = null;
        if (hostControl && typeof hostControl.suspendHistory === "function") {
          suspensionID = await hostControl.suspendHistory({
            documentID: doc.id,
            name: `Palantír: ${job.action}`,
          });
        }
        try {
          await (async () => {
            if (job.action === "adjustment_create") {
              await runBatchPlay(buildAdjustmentCreateDescriptors(ops));
              const after = snapshotDocState(doc);
              const created = doc.activeLayers && doc.activeLayers[0];
              const verified = Boolean(created && after.layer_count >= beforeSnap.layer_count + 1);
              outcome = {
                ok: verified,
                readback_verified: verified,
                may_have_written: true,
                data: {
                  created_layer_id: created ? created.id : null,
                  created_layer_name: created ? created.name : null,
                  history_index: after.history_index,
                  layer_digest: after.layer_digest,
                },
              };
              return;
            }

            if (job.action === "adjustment_update") {
              const target = findLayerById(doc.layers, ops.layer_id);
              if (!target) {
                outcome = {
                  ok: false,
                  code: "layer_not_found",
                  message: `未找到图层 layer_id=${ops.layer_id}`,
                  may_have_written: false,
                };
                return;
              }
              if (!isAdjustmentLayer(target)) {
                outcome = {
                  ok: false,
                  code: "non_adjustment_layer",
                  message: "adjustment_update 仅允许编辑调整图层，拒绝直接修改像素图层",
                  may_have_written: false,
                };
                return;
              }
              await runBatchPlay(buildAdjustmentUpdateDescriptors(ops));
              const after = snapshotDocState(doc);
              outcome = {
                ok: true,
                readback_verified: findLayerById(doc.layers, ops.layer_id) !== null,
                may_have_written: true,
                data: {
                  layer_id: ops.layer_id,
                  history_index: after.history_index,
                  layer_digest: after.layer_digest,
                },
              };
              return;
            }

            if (job.action === "layer_to_smart_object") {
              const ids = ops.layer_ids || [ops.layer_id];
              for (const id of ids) {
                if (!findLayerById(doc.layers, id)) {
                  outcome = {
                    ok: false,
                    code: "layer_not_found",
                    message: `未找到图层 layer_id=${id}`,
                    may_have_written: false,
                  };
                  return;
                }
              }
              await runBatchPlay([
                {
                  _obj: "select",
                  _target: ids.map((id) => ({ _ref: "layer", _id: id })),
                  makeVisible: false,
                },
                { _obj: "newPlacedLayer" },
              ]);
              const active = doc.activeLayers && doc.activeLayers[0];
              if (active && ops.name) active.name = ops.name;
              const after = snapshotDocState(doc);
              const verified = Boolean(active && isSmartObjectLayer(active));
              outcome = {
                ok: verified,
                readback_verified: verified,
                may_have_written: true,
                data: {
                  layer_id: active ? active.id : null,
                  name: active ? active.name : null,
                  history_index: after.history_index,
                  layer_digest: after.layer_digest,
                },
              };
              return;
            }

            if (job.action === "acr_filter_apply") {
              const target = findLayerById(doc.layers, ops.layer_id);
              if (!target) {
                outcome = {
                  ok: false,
                  code: "layer_not_found",
                  message: `未找到图层 layer_id=${ops.layer_id}`,
                  may_have_written: false,
                };
                return;
              }
              if (!isSmartObjectLayer(target)) {
                outcome = {
                  ok: false,
                  code: "smart_object_required",
                  message: "Camera Raw 智能滤镜仅允许挂在智能对象上，请先执行 layer_to_smart_object",
                  may_have_written: false,
                };
                return;
              }
              await runBatchPlay(buildAcrFilterDescriptors(ops));
              const after = snapshotDocState(doc);
              outcome = {
                ok: true,
                readback_verified: true,
                may_have_written: true,
                data: {
                  layer_id: ops.layer_id,
                  applied_keys: Object.keys(ops.params || {}),
                  history_index: after.history_index,
                  layer_digest: after.layer_digest,
                },
              };
              return;
            }

            if (job.action === "spot_heal_spots") {
              const healLayer = await doc.createPixelLayer({
                name: ops.layer_name || "Palantir Dust Heal",
                opacity: 100,
              });
              await runBatchPlay(buildSpotHealDescriptors(ops, doc.width, doc.height));
              const after = snapshotDocState(doc);
              outcome = {
                ok: true,
                readback_verified: Boolean(healLayer && healLayer.id),
                may_have_written: true,
                data: {
                  heal_layer_id: healLayer ? healLayer.id : null,
                  heal_layer_name: healLayer ? healLayer.name : ops.layer_name || "Palantir Dust Heal",
                  spot_count: (ops.spots || []).length,
                  history_index: after.history_index,
                  layer_digest: after.layer_digest,
                },
              };
              return;
            }

            if (job.action === "layer_manage") {
              if (ops.op === "create_empty") {
                const created = await doc.createPixelLayer({
                  name: ops.name || "Layer",
                  opacity: ops.opacity ?? 100,
                });
                const after = snapshotDocState(doc);
                outcome = {
                  ok: true,
                  readback_verified: Boolean(created && created.id),
                  may_have_written: true,
                  data: { layer_id: created ? created.id : null, layer_digest: after.layer_digest },
                };
                return;
              }
              if (ops.op === "group") {
                const targets = ops.layer_ids.map((id) => findLayerById(doc.layers, id));
                if (targets.some((t) => !t)) {
                  outcome = {
                    ok: false,
                    code: "layer_not_found",
                    message: "编组包含不存在的图层 ID",
                    may_have_written: false,
                  };
                  return;
                }
                const grp = await doc.createLayerGroup({
                  name: ops.name || "Group",
                  fromLayers: targets,
                });
                const after = snapshotDocState(doc);
                outcome = {
                  ok: true,
                  readback_verified: Boolean(grp && grp.id),
                  may_have_written: true,
                  data: { group_id: grp ? grp.id : null, layer_digest: after.layer_digest },
                };
                return;
              }
              const target = findLayerById(doc.layers, ops.layer_id);
              if (!target) {
                outcome = {
                  ok: false,
                  code: "layer_not_found",
                  message: `未找到图层 ${ops.layer_id}`,
                  may_have_written: false,
                };
                return;
              }
              if (ops.op === "duplicate") {
                const dup = await target.duplicate();
                if (ops.name) dup.name = ops.name;
                const after = snapshotDocState(doc);
                outcome = {
                  ok: true,
                  readback_verified: Boolean(dup && dup.id),
                  may_have_written: true,
                  data: { layer_id: dup.id, name: dup.name, layer_digest: after.layer_digest },
                };
                return;
              }
              if (ops.op === "rename") {
                target.name = ops.name;
                const after = snapshotDocState(doc);
                outcome = {
                  ok: true,
                  readback_verified: target.name === ops.name,
                  may_have_written: true,
                  data: { layer_id: target.id, name: target.name, layer_digest: after.layer_digest },
                };
                return;
              }
              if (ops.op === "set_visibility") {
                target.visible = ops.visible;
                const after = snapshotDocState(doc);
                outcome = {
                  ok: true,
                  readback_verified: Boolean(target.visible) === ops.visible,
                  may_have_written: true,
                  data: {
                    layer_id: target.id,
                    visible: Boolean(target.visible),
                    layer_digest: after.layer_digest,
                  },
                };
                return;
              }
              if (ops.op === "set_opacity") {
                const wasVisible = Boolean(target.visible);
                if (!wasVisible) {
                  target.visible = true;
                }
                try {
                  target.opacity = ops.opacity;
                } finally {
                  if (!wasVisible) {
                    target.visible = false;
                  }
                }
                const refreshed = findLayerById(doc.layers, target.id) || target;
                const after = snapshotDocState(doc);
                outcome = {
                  ok: true,
                  readback_verified: Math.abs(refreshed.opacity - ops.opacity) < 1.0,
                  may_have_written: true,
                  data: {
                    layer_id: refreshed.id,
                    opacity: refreshed.opacity,
                    visible: Boolean(refreshed.visible),
                    layer_digest: after.layer_digest,
                  },
                };
                return;
              }
              if (ops.op === "set_blend_mode") {
                target.blendMode = ops.blend_mode;
                const after = snapshotDocState(doc);
                outcome = {
                  ok: true,
                  readback_verified: String(target.blendMode) === ops.blend_mode,
                  may_have_written: true,
                  data: {
                    layer_id: target.id,
                    blend_mode: String(target.blendMode),
                    layer_digest: after.layer_digest,
                  },
                };
                return;
              }
              if (ops.op === "set_blend_if") {
                await runBatchPlay(buildBlendIfDescriptors(ops));
                const after = snapshotDocState(doc);
                outcome = {
                  ok: true,
                  readback_verified: true,
                  may_have_written: true,
                  data: {
                    layer_id: target.id,
                    channel: ops.channel || "gray",
                    this_layer: ops.this_layer || null,
                    underlying_layer: ops.underlying_layer || null,
                    layer_digest: after.layer_digest,
                  },
                };
                return;
              }
              if (ops.op === "reorder") {
                const dest = findLayerById(doc.layers, ops.target_layer_id);
                if (!dest) {
                  outcome = {
                    ok: false,
                    code: "layer_not_found",
                    message: `未找到目标图层 ${ops.target_layer_id}`,
                    may_have_written: false,
                  };
                  return;
                }
                await target.move(dest, ops.placement);
                const after = snapshotDocState(doc);
                outcome = {
                  ok: true,
                  readback_verified: true,
                  may_have_written: true,
                  data: {
                    layer_id: target.id,
                    target_layer_id: dest.id,
                    placement: ops.placement,
                    layer_digest: after.layer_digest,
                  },
                };
                return;
              }
            }

            if (job.action === "selection_op") {
              await runBatchPlay(buildSelectionDescriptors(ops));
              const after = snapshotDocState(doc);
              outcome = {
                ok: true,
                readback_verified: true,
                may_have_written: true,
                data: { op: ops.op, history_index: after.history_index },
              };
              return;
            }

            if (job.action === "mask_op") {
              const target = findLayerById(doc.layers, ops.layer_id);
              if (!target) {
                outcome = {
                  ok: false,
                  code: "layer_not_found",
                  message: `未找到图层 ${ops.layer_id}`,
                  may_have_written: false,
                };
                return;
              }
              const beforeMeta = (await queryLayerMaskMeta(doc)).get(ops.layer_id);
              const alreadyHasMask = beforeMeta
                ? Boolean(beforeMeta.hasUserMask)
                : Boolean(target.hasUserMask || target.mask);
              // Adjustment layers ship with a default white mask; replace it cleanly when requested.
              if (
                alreadyHasMask &&
                (ops.op === "add_reveal_all" ||
                  ops.op === "add_hide_all" ||
                  ops.op === "add_from_selection")
              ) {
                await runBatchPlay([
                  {
                    _obj: "select",
                    _target: [{ _ref: "layer", _id: ops.layer_id }],
                    makeVisible: false,
                  },
                  {
                    _obj: "delete",
                    _target: [{ _ref: "channel", _enum: "channel", _value: "mask" }],
                  },
                ]);
              }
              if (
                !alreadyHasMask &&
                (ops.op === "linear_gradient" || ops.op === "radial_gradient")
              ) {
                await runBatchPlay(buildMaskDescriptors({ op: "add_reveal_all", layer_id: ops.layer_id }));
              }
              if (!alreadyHasMask && ops.op === "paint_dabs") {
                await runBatchPlay(buildMaskDescriptors({ op: "add_hide_all", layer_id: ops.layer_id }));
              }
              await runBatchPlay(buildMaskDescriptors(ops));
              const afterMeta = (await queryLayerMaskMeta(doc)).get(ops.layer_id) || {};
              const after = snapshotDocState(doc);
              let verified = true;
              if (ops.op === "set_enabled" && typeof afterMeta.userMaskEnabled === "boolean") {
                verified = afterMeta.userMaskEnabled === Boolean(ops.enabled);
              } else if (ops.op === "set_density_feather") {
                if (ops.density !== undefined && typeof afterMeta.userMaskDensity === "number") {
                  verified = verified && Math.abs(afterMeta.userMaskDensity - ops.density) <= 1.0;
                }
                if (ops.feather !== undefined && typeof afterMeta.userMaskFeather === "number") {
                  verified = verified && Math.abs(afterMeta.userMaskFeather - ops.feather) <= 0.5;
                }
              } else if (
                (ops.op === "add_reveal_all" ||
                  ops.op === "add_hide_all" ||
                  ops.op === "add_from_selection") &&
                typeof afterMeta.hasUserMask === "boolean"
              ) {
                verified = afterMeta.hasUserMask === true;
              }
              outcome = {
                ok: verified,
                readback_verified: verified,
                may_have_written: true,
                data: {
                  layer_id: ops.layer_id,
                  op: ops.op,
                  has_mask: afterMeta.hasUserMask ?? true,
                  mask_enabled: afterMeta.userMaskEnabled ?? true,
                  mask_density: afterMeta.userMaskDensity,
                  mask_feather: afterMeta.userMaskFeather,
                  layer_digest: after.layer_digest,
                },
              };
              return;
            }

            if (job.action === "canvas_transform") {
              await runBatchPlay(buildCanvasTransformDescriptors(ops, doc.width, doc.height));
              const after = snapshotDocState(doc);
              outcome = {
                ok: true,
                readback_verified: true,
                may_have_written: true,
                data: {
                  op: ops.op,
                  width: after.width,
                  height: after.height,
                  history_index: after.history_index,
                },
              };
              return;
            }

            if (job.action === "history_snapshot") {
              await runBatchPlay(buildHistorySnapshotDescriptors(ops));
              const after = snapshotDocState(doc);
              outcome = {
                ok: true,
                readback_verified: true,
                may_have_written: true,
                data: {
                  op: ops.op,
                  history_index: after.history_index,
                  layer_digest: after.layer_digest,
                },
              };
              return;
            }
          })();
        } finally {
          if (
            suspensionID !== null &&
            hostControl &&
            typeof hostControl.resumeHistory === "function"
          ) {
            await hostControl.resumeHistory(suspensionID);
          }
        }
      },
      { commandName: `Palantír: ${job.action}` }
    );

    return (
      outcome || {
        ok: false,
        code: "handler_no_outcome",
        message: `Action ${job.action} 未产生回执`,
        may_have_written: true,
      }
    );
  }

  async function dispatch(job) {
    const readActions = new Set([
      "doc_info",
      "layer_tree",
      "history_list",
      "selection_info",
      "export_preview",
    ]);
    try {
      if (readActions.has(job.action)) {
        return await handleRead(job);
      }
      return await handleWrite(job);
    } catch (err) {
      return {
        ok: false,
        code: "uxp_execution_error",
        message: err && err.message ? err.message : String(err),
        may_have_written: !readActions.has(job.action),
      };
    }
  }

  return { dispatch, snapshotDocState, serializeLayerTree };
}

module.exports = {
  createPSHandlers,
  serializeLayerTree,
  snapshotDocState,
  isAdjustmentLayer,
  isSmartObjectLayer,
};
