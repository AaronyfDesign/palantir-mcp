/**
 * Offline Node.js unit & protocol tests for PalantirPS.uxp (descriptors + handlers + poll client).
 */

import assert from "node:assert/strict";
import { createRequire } from "node:module";
import test from "node:test";

const require = createRequire(import.meta.url);
const descriptors = require("../plugins/PalantirPS.uxp/descriptors.js");
const { createPSHandlers } = require("../plugins/PalantirPS.uxp/psHandlers.js");
const { PSBridgePollClient } = require("../plugins/PalantirPS.uxp/bridgeClient.js");

function makeMockEnv() {
  const executedDescriptors = [];
  let tempDeleted = false;

  const layers = [
    {
      id: 1,
      name: "Background",
      kind: "LayerKind.PIXEL",
      visible: true,
      opacity: 100,
      blendMode: "normal",
      isBackgroundLayer: true,
      hasUserMask: false,
      layers: [],
    },
    {
      id: 2,
      name: "Base SO",
      kind: "LayerKind.SMARTOBJECT",
      visible: true,
      opacity: 100,
      blendMode: "normal",
      isBackgroundLayer: false,
      hasUserMask: false,
      layers: [],
    },
    {
      id: 3,
      name: "Curves 1",
      kind: "LayerKind.CURVES",
      visible: true,
      opacity: 85,
      blendMode: "normal",
      isBackgroundLayer: false,
      hasUserMask: true,
      userMaskEnabled: true,
      layers: [],
    },
  ];

  const historyStates = [
    { id: 1, name: "Open", snapshot: true },
    { id: 2, name: "Convert to Smart Object", snapshot: false },
  ];

  const doc = {
    id: 77,
    title: "portrait.psd",
    path: "/tmp/portrait.psd",
    width: 4000,
    height: 6000,
    resolution: 300,
    mode: "RGBColorMode",
    bitsPerChannel: "BitsPerChannelType.SIXTEEN",
    layers,
    activeLayers: [layers[0]],
    historyStates,
    activeHistoryState: historyStates[1],
    selection: { bounds: { left: 100, top: 200, right: 900, bottom: 1200 } },
    async suspendHistory(_opts, fn) {
      await fn();
    },
    async createPixelLayer(opts) {
      const created = {
        id: 20 + layers.length,
        name: opts.name || "Layer",
        kind: "LayerKind.PIXEL",
        visible: true,
        opacity: opts.opacity ?? 100,
        blendMode: "normal",
        isBackgroundLayer: false,
        hasUserMask: false,
        layers: [],
      };
      layers.unshift(created);
      doc.activeLayers = [created];
      const nextHist = { id: historyStates.length + 1, name: created.name, snapshot: false };
      historyStates.push(nextHist);
      doc.activeHistoryState = nextHist;
      return created;
    },
    async duplicate() {
      return {
        width: 4000,
        height: 6000,
        async resizeImage(w, h) {
          this.width = w;
          this.height = h;
        },
        saveAs: {
          async jpg() {},
        },
        async closeWithoutSaving() {},
      };
    },
    saveAs: {
      async jpg() {},
      async psd() {},
      async png() {},
      async tiff() {},
    },
  };

  const action = {
    async batchPlay(descs) {
      executedDescriptors.push(...descs);
      for (const d of descs) {
        if (d._obj === "make" && d._target?.[0]?._ref === "adjustmentLayer") {
          const created = {
            id: 10 + layers.length,
            name: d.using.name || "Adjustment",
            kind: "LayerKind.CURVES",
            visible: true,
            opacity: d.using.opacity ? d.using.opacity._value : 100,
            blendMode: d.using.mode ? d.using.mode._value : "normal",
            isBackgroundLayer: false,
            hasUserMask: false,
            layers: [],
          };
          layers.unshift(created);
          doc.activeLayers = [created];
          const nextHist = { id: historyStates.length + 1, name: "Adjustment", snapshot: false };
          historyStates.push(nextHist);
          doc.activeHistoryState = nextHist;
        }
      }
      return [];
    },
  };

  const core = {
    async executeAsModal(fn) {
      return await fn();
    },
  };

  const localFileSystem = {
    async getTemporaryFolder() {
      return {
        async createFile() {
          return {
            async read() {
              return new Uint8Array([0xff, 0xd8, 0xff, 0xe0, 0x00, 0x10, 0xff, 0xd9]).buffer;
            },
            async delete() {
              tempDeleted = true;
            },
          };
        },
      };
    },
    async getEntryWithUrl(url) {
      return { url, isFile: true };
    },
  };

  return {
    app: { activeDocument: doc },
    core,
    action,
    localFileSystem,
    doc,
    executedDescriptors,
    isTempDeleted: () => tempDeleted,
  };
}

test("all 10 adjustment layer descriptor builders produce valid batchPlay payloads", () => {
  const cases = [
    ["curves", { composite: [[0, 0], [128, 145], [255, 255]] }],
    ["levels", { composite: { input_black: 5, input_white: 250, gamma: 1.1 } }],
    ["exposure", { exposure: 0.5, offset: 0, gamma: 1.0 }],
    ["hue_saturation", { hue: -10, saturation: 15, lightness: 0, colorize: false }],
    ["color_balance", { shadows: [-5, 0, 5], preserve_luminosity: true }],
    ["selective_color", { method: "relative", colors: { reds: { cyan: -10, yellow: 5 } } }],
    ["vibrance", { vibrance: 20, saturation: -5 }],
    ["black_and_white", { red: 40, yellow: 60, blue: 20, tint: true, tint_hue: 35, tint_saturation: 15 }],
    ["photo_filter", { preset: "warming_85", density: 25 }],
    ["brightness_contrast", { brightness: 10, contrast: 12, use_legacy: false }],
  ];
  for (const [adjType, params] of cases) {
    const createDescs = descriptors.buildAdjustmentCreateDescriptors({
      adjustment_type: adjType,
      params,
      name: `Test ${adjType}`,
      opacity: 90,
      blend_mode: "normal",
    });
    assert.equal(createDescs.length, 1);
    assert.equal(createDescs[0]._obj, "make");
    assert.equal(createDescs[0].using.name, `Test ${adjType}`);
  }
});

test("ACR filter descriptor maps known sliders and rejects unknown sliders", () => {
  const descs = descriptors.buildAcrFilterDescriptors({
    layer_id: 2,
    params: { Exposure: 0.4, Highlights: -30, Clarity: 12 },
  });
  assert.equal(descs.length, 2);
  assert.equal(descs[1]._obj, "Adobe Camera Raw Filter");
  assert.equal(descs[1].Ex12, 0.4);
  assert.equal(descs[1].Hi12, -30);
  assert.equal(descs[1].Cl12, 12);

  assert.throws(() =>
    descriptors.buildAcrFilterDescriptors({ layer_id: 2, params: { FakeSlider: 1 } })
  );
});

test("handlers enforce optimistic concurrency, non-destructive guards, and preview cleanup", async () => {
  const env = makeMockEnv();
  const handlers = createPSHandlers(env);

  // Read doc_info
  const info = await handlers.dispatch({ action: "doc_info" });
  assert.equal(info.ok, true);
  assert.equal(info.data.doc_id, 77);
  assert.equal(info.data.layer_count, 3);

  // Stale token rejected before touching document
  const stale = await handlers.dispatch({
    action: "adjustment_create",
    expected_state: { doc_id: 77, history_index: 999, layer_digest: info.data.layer_digest },
    ops: { adjustment_type: "vibrance", params: { vibrance: 10 } },
  });
  assert.equal(stale.ok, false);
  assert.equal(stale.code, "stale_token");
  assert.equal(stale.may_have_written, false);
  assert.equal(env.executedDescriptors.length, 0);

  // Non-destructive guard: ACR filter refuses non-SmartObject pixel layer (id=1)
  const acrBad = await handlers.dispatch({
    action: "acr_filter_apply",
    expected_state: {
      doc_id: 77,
      history_index: info.data.history_index,
      layer_digest: info.data.layer_digest,
    },
    ops: { layer_id: 1, params: { Exposure: 0.2 } },
  });
  assert.equal(acrBad.ok, false);
  assert.equal(acrBad.code, "smart_object_required");
  assert.equal(acrBad.may_have_written, false);

  // Non-destructive guard: adjustment_update refuses pixel layer (id=1)
  const adjBad = await handlers.dispatch({
    action: "adjustment_update",
    expected_state: {
      doc_id: 77,
      history_index: info.data.history_index,
      layer_digest: info.data.layer_digest,
    },
    ops: { layer_id: 1, adjustment_type: "curves", params: { composite: [[0, 0], [255, 255]] } },
  });
  assert.equal(adjBad.ok, false);
  assert.equal(adjBad.code, "non_adjustment_layer");

  // Valid adjustment_create passes readback_verified=true
  const adjOk = await handlers.dispatch({
    action: "adjustment_create",
    expected_state: {
      doc_id: 77,
      history_index: info.data.history_index,
      layer_digest: info.data.layer_digest,
    },
    ops: {
      adjustment_type: "curves",
      name: "Film S-Curve",
      params: { composite: [[0, 0], [128, 138], [255, 255]] },
    },
  });
  assert.equal(adjOk.ok, true);
  assert.equal(adjOk.readback_verified, true);
  assert.equal(adjOk.data.created_layer_name, "Film S-Curve");

  // export_preview always cleans up temp file
  const preview = await handlers.dispatch({ action: "export_preview", ops: { max_edge: 800 } });
  assert.equal(preview.ok, true);
  assert.ok(preview.data.base64.length > 0);
  assert.equal(env.isTempDeleted(), true);
});

test("PSBridgePollClient polls, dispatches, and acks with photoshop-uxp header", async () => {
  const seenRequests = [];
  const fakeFetch = async (url, init) => {
    seenRequests.push({ url, headers: init.headers, body: JSON.parse(init.body) });
    if (url.endsWith("/bridge/worker/poll")) {
      return {
        ok: true,
        status: 200,
        async json() {
          return {
            protocol: 1,
            server_epoch: "ps-epoch-1",
            job: { request_id: "req-1", action: "doc_info", ops: {} },
          };
        },
      };
    }
    return { ok: true, status: 200, async json() { return { ok: true }; } };
  };

  const client = new PSBridgePollClient({
    baseUrl: "http://127.0.0.1:8770",
    instanceId: "uxp-unit-1",
    fetchImpl: fakeFetch,
    dispatch: async (job) => ({ ok: true, data: { doc_id: 77, action: job.action } }),
  });

  const outcome = await client.pollOnce();
  assert.equal(outcome.result.ok, true);
  assert.equal(seenRequests.length, 2);
  assert.equal(seenRequests[0].headers["X-Palantir-Client"], "photoshop-uxp");
  assert.equal(seenRequests[1].body.request_id, "req-1");
  assert.equal(seenRequests[1].body.server_epoch, "ps-epoch-1");
});

test("P1 descriptors: gradient_map, select_color_range, set_blend_if, spot_heal_spots", async () => {
  const gm = descriptors.buildAdjustmentPayload("gradient_map", {
    stops: [
      { location: 13, color: [52, 34, 28] },
      { location: 51, color: [192, 146, 122] },
      { location: 91, color: [246, 232, 222] },
    ],
  });
  assert.equal(gm._obj, "gradientMapClass");
  assert.equal(gm.gradient.colors.length, 3);
  assert.equal(gm.gradient.colors[1].location, Math.round(0.51 * 4096));

  const crSkin = descriptors.buildSelectionDescriptors({
    op: "select_color_range",
    mode: "skin_tones",
    fuzziness: 45,
    detect_faces: true,
  });
  assert.equal(crSkin[0]._obj, "colorRange");
  assert.equal(crSkin[0].colors._value, "skinTones");

  const crColor = descriptors.buildSelectionDescriptors({
    op: "select_color_range",
    mode: "sampled_color",
    fuzziness: 35,
    sampled_rgb: [210, 160, 130],
  });
  assert.equal(crColor[0]._obj, "colorRange");
  assert.equal(crColor[0].minimum.red, 210);

  const bi = descriptors.buildBlendIfDescriptors({
    layer_id: 3,
    channel: "gray",
    underlying_layer: { black_min: 0, black_max: 0, white_min: 200, white_max: 245 },
  });
  assert.equal(bi[0]._obj, "set");
  assert.equal(bi[0].to.blendRange[0].destWhiteMin, 200);
  assert.equal(bi[0].to.blendRange[0].destWhiteMax, 245);

  const healDescs = descriptors.buildSpotHealDescriptors(
    {
      spots: [
        { x: 0.25, y: 0.2, radius: 0.01 },
        { x: 0.7, y: 0.3, radius: 0.015 },
      ],
      feather_px: 2.0,
    },
    4000,
    6000
  );
  assert.equal(healDescs[0]._obj, "set");
  assert.equal(healDescs[1]._obj, "addTo");
  assert.equal(healDescs[2]._obj, "feather");
  assert.equal(healDescs[3]._obj, "fill");
  assert.equal(healDescs[3].using._value, "contentAware");
  assert.equal(healDescs[3].sampleAllLayers, true);
  assert.equal(healDescs[4]._obj, "set");
  assert.equal(healDescs[4].to._value, "none");

  const env = makeMockEnv();
  const handlers = createPSHandlers(env);
  const info = await handlers.dispatch({ action: "doc_info", ops: {} });
  const biRes = await handlers.dispatch({
    action: "layer_manage",
    expected_state: {
      doc_id: 77,
      history_index: info.data.history_index,
      layer_digest: info.data.layer_digest,
    },
    ops: {
      op: "set_blend_if",
      layer_id: 3,
      channel: "gray",
      underlying_layer: { black_min: 0, black_max: 35, white_min: 255, white_max: 255 },
    },
  });
  assert.equal(biRes.ok, true);
  assert.equal(biRes.readback_verified, true);

  const info2 = await handlers.dispatch({ action: "doc_info", ops: {} });
  const healRes = await handlers.dispatch({
    action: "spot_heal_spots",
    expected_state: {
      doc_id: 77,
      history_index: info2.data.history_index,
      layer_digest: info2.data.layer_digest,
    },
    ops: {
      layer_name: "Palantir Dust Heal",
      spots: [{ x: 0.3, y: 0.2, radius: 0.01 }],
      feather_px: 2.0,
    },
  });
  assert.equal(healRes.ok, true);
  assert.equal(healRes.readback_verified, true);
  assert.equal(healRes.data.heal_layer_name, "Palantir Dust Heal");
  assert.equal(healRes.data.spot_count, 1);
});

test("PSBridgePollClient discovers PS Bridge on fallback port in 8770-8779 pool", async () => {
  const { PSBridgePollClient } = require("../plugins/PalantirPS.uxp/bridgeClient.js");
  const client = new PSBridgePollClient({
    baseUrl: "http://127.0.0.1:8770",
    dispatch: async () => ({ ok: true }),
    fetchImpl: async (url) => {
      if (url === "http://127.0.0.1:8772/bridge/health") {
        return {
          ok: true,
          status: 200,
          async json() {
            return { ok: true, host: "photoshop", protocol: 1 };
          },
        };
      }
      throw new Error("ECONNREFUSED");
    },
  });
  client._running = true;
  const found = await client._discoverBridgeUrl();
  assert.equal(found, true);
  assert.equal(client.baseUrl, "http://127.0.0.1:8772");
});
