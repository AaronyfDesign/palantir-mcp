/**
 * Pure batchPlay ActionManager descriptor builders & deterministic layer digest.
 * Zero UXP runtime dependencies so it can be unit-tested directly under Node.js.
 */

"use strict";

const CURVE_CHANNEL_MAP = {
  composite: "composite",
  red: "red",
  green: "green",
  blue: "blue",
};

const SELECTIVE_COLOR_MAP = {
  reds: "reds",
  yellows: "yellows",
  greens: "greens",
  cyans: "cyans",
  blues: "blues",
  magentas: "magentas",
  whites: "whites",
  neutrals: "neutrals",
  blacks: "blacks",
};

const PHOTO_FILTER_RGB = {
  warming_85: [236, 138, 0],
  warming_lba: [250, 150, 0],
  warming_81: [235, 177, 19],
  cooling_80: [0, 109, 255],
  cooling_lbb: [0, 93, 255],
  cooling_82: [0, 181, 255],
  red: [234, 26, 26],
  orange: [243, 132, 23],
  yellow: [249, 227, 28],
  green: [25, 201, 25],
  cyan: [29, 203, 234],
  blue: [29, 53, 234],
  violet: [155, 29, 234],
  magenta: [227, 24, 227],
  sepia: [172, 122, 51],
  deep_red: [255, 0, 0],
  deep_blue: [0, 34, 205],
  deep_emerald: [0, 141, 0],
  deep_yellow: [255, 213, 0],
  underwater: [0, 194, 177],
};

// Camera Raw Filter batchPlay key mapping for bounded numeric targets.
const ACR_DESCRIPTOR_KEYS = {
  Exposure: "Ex12",
  Contrast: "Cr12",
  Highlights: "Hi12",
  Shadows: "Sh12",
  Whites: "Wh12",
  Blacks: "Bk12",
  Texture: "CrTx",
  Clarity: "Cl12",
  Dehaze: "Dhze",
  Vibrance: "Vibr",
  Saturation: "Strt",
  Temperature: "Temp",
  Tint: "Tint",
  Sharpness: "Shrp",
  SharpenRadius: "ShpR",
  SharpenDetail: "ShpD",
  SharpenEdgeMasking: "ShpM",
  LuminanceSmoothing: "LNR ",
  ColorNoiseReduction: "CNR ",
  GrainAmount: "Grna",
  GrainSize: "GrnS",
  GrainFrequency: "GrnF",
  PostCropVignetteAmount: "PCVA",
};

function rgbColorObj([r, g, b]) {
  return { _obj: "RGBColor", red: r, grain: g, blue: b };
}

function computeLayerDigest(layers) {
  const parts = [];
  function walk(nodes, depth) {
    if (!Array.isArray(nodes)) return;
    for (const node of nodes) {
      parts.push(
        [
          depth,
          node.id ?? "",
          node.name ?? "",
          node.kind ?? "",
          node.visible ? 1 : 0,
          Math.round((node.opacity ?? 100) * 100),
          node.blend_mode ?? "",
          node.has_mask ? 1 : 0,
          node.mask_enabled ? 1 : 0,
        ].join("|")
      );
      if (Array.isArray(node.children) && node.children.length > 0) {
        walk(node.children, depth + 1);
      }
    }
  }
  walk(layers, 0);
  const input = parts.join("\n");
  let h1 = 0x811c9dc5;
  let h2 = 0x9e3779b9;
  for (let i = 0; i < input.length; i++) {
    const ch = input.charCodeAt(i);
    h1 ^= ch;
    h1 = Math.imul(h1, 0x01000193) >>> 0;
    h2 ^= ch + (i & 0xff);
    h2 = Math.imul(h2, 0x85ebca6b) >>> 0;
  }
  return h1.toString(16).padStart(8, "0") + h2.toString(16).padStart(8, "0");
}

function buildAdjustmentPayload(adjType, params) {
  switch (adjType) {
    case "curves": {
      const adjustments = Object.entries(params).map(([ch, points]) => ({
        _obj: "curvesAdjustment",
        channel: { _ref: "channel", _enum: "channel", _value: CURVE_CHANNEL_MAP[ch] || ch },
        curve: points.map(([x, y]) => ({ _obj: "paint", horizontal: x, vertical: y })),
      }));
      return {
        _obj: "curves",
        presetKind: { _enum: "presetKindType", _value: "presetKindCustom" },
        adjustment: adjustments,
      };
    }
    case "levels": {
      const adjustments = Object.entries(params).map(([ch, cfg]) => {
        const entry = {
          _obj: "levelsAdjustment",
          channel: { _ref: "channel", _enum: "channel", _value: CURVE_CHANNEL_MAP[ch] || ch },
        };
        if (cfg.input_black !== undefined || cfg.input_white !== undefined) {
          entry.input = [cfg.input_black ?? 0, cfg.input_white ?? 255];
        }
        if (cfg.gamma !== undefined) entry.gamma = cfg.gamma;
        if (cfg.output_black !== undefined || cfg.output_white !== undefined) {
          entry.output = [cfg.output_black ?? 0, cfg.output_white ?? 255];
        }
        return entry;
      });
      return {
        _obj: "levels",
        presetKind: { _enum: "presetKindType", _value: "presetKindCustom" },
        adjustment: adjustments,
      };
    }
    case "exposure": {
      const obj = {
        _obj: "exposure",
        presetKind: { _enum: "presetKindType", _value: "presetKindCustom" },
      };
      if (params.exposure !== undefined) obj.exposure = params.exposure;
      if (params.offset !== undefined) obj.offset = params.offset;
      if (params.gamma !== undefined) obj.gammaCorrection = params.gamma;
      return obj;
    }
    case "hue_saturation":
      return {
        _obj: "hueSaturation",
        presetKind: { _enum: "presetKindType", _value: "presetKindCustom" },
        colorize: Boolean(params.colorize),
        adjustment: [
          {
            _obj: "hueSatAdjustmentV2",
            hue: params.hue ?? 0,
            saturation: params.saturation ?? 0,
            lightness: params.lightness ?? 0,
          },
        ],
      };
    case "color_balance": {
      const obj = {
        _obj: "colorBalance",
        preserveLuminosity: params.preserve_luminosity !== false,
      };
      if (params.shadows) obj.shadowLevels = params.shadows;
      if (params.midtones) obj.midtoneLevels = params.midtones;
      if (params.highlights) obj.highlightLevels = params.highlights;
      return obj;
    }
    case "selective_color": {
      const methodVal = params.method === "absolute" ? "absolute" : "relative";
      const list = Object.entries(params.colors || {}).map(([range, cmyk]) => {
        const entry = {
          _obj: "colorCorrection",
          colors: { _enum: "colors", _value: SELECTIVE_COLOR_MAP[range] || range },
        };
        if (cmyk.cyan !== undefined) entry.cyan = { _unit: "percentUnit", _value: cmyk.cyan };
        if (cmyk.magenta !== undefined) entry.magenta = { _unit: "percentUnit", _value: cmyk.magenta };
        if (cmyk.yellow !== undefined) entry.yellowColor = { _unit: "percentUnit", _value: cmyk.yellow };
        if (cmyk.black !== undefined) entry.black = { _unit: "percentUnit", _value: cmyk.black };
        return entry;
      });
      return {
        _obj: "selectiveColor",
        presetKind: { _enum: "presetKindType", _value: "presetKindCustom" },
        method: { _enum: "correctionMethod", _value: methodVal },
        colorCorrection: list,
      };
    }
    case "vibrance": {
      const obj = { _obj: "vibrance" };
      if (params.vibrance !== undefined) obj.vibrance = params.vibrance;
      if (params.saturation !== undefined) obj.Strt = params.saturation;
      return obj;
    }
    case "black_and_white": {
      const obj = {
        _obj: "blackAndWhite",
        presetKind: { _enum: "presetKindType", _value: "presetKindCustom" },
      };
      for (const ch of ["red", "yellow", "green", "cyan", "blue", "magenta"]) {
        if (params[ch] !== undefined) obj[ch] = params[ch];
      }
      if (params.tint !== undefined) obj.useTint = Boolean(params.tint);
      if (params.tint_hue !== undefined || params.tint_saturation !== undefined) {
        obj.tintColor = {
          _obj: "HSBColorClass",
          hue: { _unit: "angleUnit", _value: params.tint_hue ?? 40 },
          saturation: params.tint_saturation ?? 25,
          brightness: 50,
        };
      }
      return obj;
    }
    case "photo_filter": {
      const rgb = params.color_rgb || PHOTO_FILTER_RGB[params.preset] || PHOTO_FILTER_RGB.warming_85;
      return {
        _obj: "photoFilter",
        color: rgbColorObj(rgb),
        density: params.density ?? 25,
        preserveLuminosity: params.preserve_luminosity !== false,
      };
    }
    case "brightness_contrast": {
      const obj = { _obj: "brightnessEvent", useLegacy: Boolean(params.use_legacy) };
      if (params.brightness !== undefined) obj.brightness = params.brightness;
      if (params.contrast !== undefined) obj.center = params.contrast;
      return obj;
    }
    case "gradient_map": {
      return {
        _obj: "gradientMapClass",
        dither: params.dither !== false,
        reverse: Boolean(params.reverse),
        gradient: {
          _obj: "gradientClassEvent",
          name: "Palantir Gradient Map",
          gradientForm: { _enum: "gradientForm", _value: "customStops" },
          interfaceIconFrameDimmed: 4096,
          colors: (params.stops || []).map((s) => ({
            _obj: "colorStop",
            color: rgbColorObj(s.color),
            type: { _enum: "colorStopType", _value: "userStop" },
            location: Math.round((s.location / 100) * 4096),
            midpoint: s.midpoint ?? 50,
          })),
          transparency: [
            { _obj: "transferSpec", opacity: { _unit: "percentUnit", _value: 100 }, location: 0, midpoint: 50 },
            { _obj: "transferSpec", opacity: { _unit: "percentUnit", _value: 100 }, location: 4096, midpoint: 50 },
          ],
        },
      };
    }
    default:
      throw new Error(`Unsupported adjustment_type: ${adjType}`);
  }
}

function buildAdjustmentCreateDescriptors(ops) {
  const usingObj = {
    _obj: "adjustmentLayer",
    type: buildAdjustmentPayload(ops.adjustment_type, ops.params),
  };
  if (ops.name) usingObj.name = ops.name;
  if (ops.opacity !== undefined) usingObj.opacity = { _unit: "percentUnit", _value: ops.opacity };
  if (ops.blend_mode) usingObj.mode = { _enum: "blendMode", _value: ops.blend_mode };
  if (ops.clip_to_below === true) usingObj.group = true;
  return [{ _obj: "make", _target: [{ _ref: "adjustmentLayer" }], using: usingObj }];
}

function buildAdjustmentUpdateDescriptors(ops) {
  const descriptors = [
    { _obj: "select", _target: [{ _ref: "layer", _id: ops.layer_id }], makeVisible: false },
    {
      _obj: "set",
      _target: [{ _ref: "adjustmentLayer", _enum: "ordinal", _value: "targetEnum" }],
      to: buildAdjustmentPayload(ops.adjustment_type, ops.params),
    },
  ];
  if (ops.opacity !== undefined || ops.blend_mode !== undefined) {
    const layerTo = { _obj: "layer" };
    if (ops.opacity !== undefined) layerTo.opacity = { _unit: "percentUnit", _value: ops.opacity };
    if (ops.blend_mode !== undefined) layerTo.mode = { _enum: "blendMode", _value: ops.blend_mode };
    descriptors.push({
      _obj: "set",
      _target: [{ _ref: "layer", _id: ops.layer_id }],
      to: layerTo,
    });
  }
  return descriptors;
}

function buildAcrFilterDescriptors(ops) {
  const filterDesc = { _obj: "Adobe Camera Raw Filter" };
  for (const [key, val] of Object.entries(ops.params || {})) {
    const acrKey = ACR_DESCRIPTOR_KEYS[key];
    if (!acrKey) throw new Error(`Unsupported ACR parameter: ${key}`);
    filterDesc[acrKey] = val;
  }
  return [
    { _obj: "select", _target: [{ _ref: "layer", _id: ops.layer_id }], makeVisible: false },
    filterDesc,
  ];
}

function buildSelectionDescriptors(ops) {
  switch (ops.op) {
    case "select_subject":
      return [{ _obj: "autoCutout", sampleAllLayers: true }];
    case "select_sky":
      return [{ _obj: "selectSky" }];
    case "select_color_range":
      if (ops.mode === "skin_tones") {
        return [
          {
            _obj: "colorRange",
            colors: { _enum: "colors", _value: "skinTones" },
            fuzziness: ops.fuzziness ?? 40,
            detectFaces: ops.detect_faces !== false,
          },
        ];
      }
      return [
        {
          _obj: "colorRange",
          fuzziness: ops.fuzziness ?? 40,
          minimum: rgbColorObj(ops.sampled_rgb),
          maximum: rgbColorObj(ops.sampled_rgb),
          colorModel: 0,
        },
      ];
    case "feather":
      return [{ _obj: "feather", radius: { _unit: "pixelsUnit", _value: ops.radius } }];
    case "expand":
      return [{ _obj: "expand", by: { _unit: "pixelsUnit", _value: ops.radius } }];
    case "contract":
      return [{ _obj: "contract", by: { _unit: "pixelsUnit", _value: ops.radius } }];
    case "invert":
      return [{ _obj: "inverse" }];
    case "deselect":
      return [
        {
          _obj: "set",
          _target: [{ _ref: "channel", _property: "selection" }],
          to: { _enum: "ordinal", _value: "none" },
        },
      ];
    default:
      throw new Error(`Unsupported selection op: ${ops.op}`);
  }
}

function buildMaskDescriptors(ops) {
  const selectLayer = {
    _obj: "select",
    _target: [{ _ref: "layer", _id: ops.layer_id }],
    makeVisible: false,
  };
  switch (ops.op) {
    case "add_reveal_all":
      return [
        selectLayer,
        {
          _obj: "make",
          new: { _class: "channel" },
          at: { _ref: "channel", _enum: "channel", _value: "mask" },
          using: { _enum: "userMaskEnabled", _value: "revealAll" },
        },
      ];
    case "add_hide_all":
      return [
        selectLayer,
        {
          _obj: "make",
          new: { _class: "channel" },
          at: { _ref: "channel", _enum: "channel", _value: "mask" },
          using: { _enum: "userMaskEnabled", _value: "hideAll" },
        },
      ];
    case "add_from_selection":
      return [
        selectLayer,
        {
          _obj: "make",
          new: { _class: "channel" },
          at: { _ref: "channel", _enum: "channel", _value: "mask" },
          using: { _enum: "userMaskEnabled", _value: "revealSelection" },
        },
      ];
    case "invert":
      return [
        selectLayer,
        {
          _obj: "select",
          _target: [{ _ref: "channel", _enum: "channel", _value: "mask" }],
          makeVisible: false,
        },
        { _obj: "invert" },
      ];
    case "set_enabled":
      return [
        selectLayer,
        {
          _obj: "set",
          _target: [{ _ref: "layer", _enum: "ordinal", _value: "targetEnum" }],
          to: { _obj: "layer", userMaskEnabled: Boolean(ops.enabled) },
        },
      ];
    case "set_density_feather": {
      const steps = [selectLayer];
      if (ops.density !== undefined) {
        steps.push({
          _obj: "set",
          _target: [{ _ref: "layer", _enum: "ordinal", _value: "targetEnum" }],
          to: { _obj: "layer", userMaskDensity: { _unit: "percentUnit", _value: ops.density } },
        });
      }
      if (ops.feather !== undefined) {
        steps.push({
          _obj: "set",
          _target: [{ _ref: "layer", _enum: "ordinal", _value: "targetEnum" }],
          to: { _obj: "layer", userMaskFeather: { _unit: "pixelsUnit", _value: ops.feather } },
        });
      }
      return steps;
    }
    case "linear_gradient":
    case "radial_gradient": {
      const isRadial = ops.op === "radial_gradient";
      const fromPt = isRadial ? ops.center : ops.start;
      const toPt = isRadial ? ops.edge : ops.end;
      const startColor = ops.invert ? rgbColorObj([0, 0, 0]) : rgbColorObj([255, 255, 255]);
      const endColor = ops.invert ? rgbColorObj([255, 255, 255]) : rgbColorObj([0, 0, 0]);
      const mid = typeof ops.midpoint === "number" ? ops.midpoint : 50;
      return [
        selectLayer,
        {
          _obj: "select",
          _target: [{ _ref: "channel", _enum: "channel", _value: "mask" }],
          makeVisible: false,
        },
        {
          _obj: "gradientClassEvent",
          from: {
            _obj: "paint",
            horizontal: { _unit: "percentUnit", _value: fromPt[0] * 100 },
            vertical: { _unit: "percentUnit", _value: fromPt[1] * 100 },
          },
          to: {
            _obj: "paint",
            horizontal: { _unit: "percentUnit", _value: toPt[0] * 100 },
            vertical: { _unit: "percentUnit", _value: toPt[1] * 100 },
          },
          type: { _enum: "gradientType", _value: isRadial ? "radial" : "linear" },
          dither: true,
          useLegacy: false,
          gradient: {
            _obj: "gradientClassEvent",
            name: "Palantir Mask Gradient",
            gradientForm: { _enum: "gradientForm", _value: "customStops" },
            interfaceIconFrameDimmed: 4096,
            colors: [
              {
                _obj: "colorStop",
                color: startColor,
                type: { _enum: "colorStopType", _value: "userStop" },
                location: 0,
                midpoint: mid,
              },
              {
                _obj: "colorStop",
                color: endColor,
                type: { _enum: "colorStopType", _value: "userStop" },
                location: 4096,
                midpoint: 50,
              },
            ],
            transparency: [
              { _obj: "transferSpec", opacity: { _unit: "percentUnit", _value: 100 }, location: 0, midpoint: 50 },
              { _obj: "transferSpec", opacity: { _unit: "percentUnit", _value: 100 }, location: 4096, midpoint: 50 },
            ],
          },
        },
        {
          _obj: "select",
          _target: [{ _ref: "channel", _enum: "channel", _value: "RGB" }],
          makeVisible: false,
        },
      ];
    }
    case "paint_dabs": {
      const steps = [
        selectLayer,
        {
          _obj: "select",
          _target: [{ _ref: "channel", _enum: "channel", _value: "mask" }],
          makeVisible: false,
        },
      ];
      for (const dab of ops.dabs || []) {
        const isWhite = dab.color !== "black";
        const c = isWhite ? rgbColorObj([255, 255, 255]) : rgbColorObj([0, 0, 0]);
        steps.push({
          _obj: "gradientClassEvent",
          from: {
            _obj: "paint",
            horizontal: { _unit: "percentUnit", _value: dab.x * 100 },
            vertical: { _unit: "percentUnit", _value: dab.y * 100 },
          },
          to: {
            _obj: "paint",
            horizontal: { _unit: "percentUnit", _value: Math.min(100, (dab.x + dab.radius) * 100) },
            vertical: { _unit: "percentUnit", _value: dab.y * 100 },
          },
          type: { _enum: "gradientType", _value: "radial" },
          opacity: { _unit: "percentUnit", _value: dab.opacity },
          mode: { _enum: "blendMode", _value: isWhite ? "screen" : "multiply" },
          dither: true,
          useLegacy: false,
          gradient: {
            _obj: "gradientClassEvent",
            name: "Palantir Soft Mask Dab",
            gradientForm: { _enum: "gradientForm", _value: "customStops" },
            interfaceIconFrameDimmed: 4096,
            colors: [
              {
                _obj: "colorStop",
                color: c,
                type: { _enum: "colorStopType", _value: "userStop" },
                location: 0,
                midpoint: 50,
              },
              {
                _obj: "colorStop",
                color: c,
                type: { _enum: "colorStopType", _value: "userStop" },
                location: 4096,
                midpoint: 50,
              },
            ],
            transparency: [
              {
                _obj: "transferSpec",
                opacity: { _unit: "percentUnit", _value: 100 },
                location: 0,
                midpoint: 45,
              },
              {
                _obj: "transferSpec",
                opacity: { _unit: "percentUnit", _value: 0 },
                location: 4096,
                midpoint: 50,
              },
            ],
          },
        });
      }
      steps.push({
        _obj: "select",
        _target: [{ _ref: "channel", _enum: "channel", _value: "RGB" }],
        makeVisible: false,
      });
      return steps;
    }
    default:
      throw new Error(`Unsupported mask op: ${ops.op}`);
  }
}

function buildCanvasTransformDescriptors(ops, docWidth, docHeight) {
  switch (ops.op) {
    case "crop": {
      const b = ops.bounds;
      const isNorm = ops.unit !== "pixels";
      return [
        {
          _obj: "crop",
          to: {
            _obj: "rectangle",
            top: { _unit: "pixelsUnit", _value: isNorm ? b.top * docHeight : b.top },
            left: { _unit: "pixelsUnit", _value: isNorm ? b.left * docWidth : b.left },
            bottom: { _unit: "pixelsUnit", _value: isNorm ? b.bottom * docHeight : b.bottom },
            right: { _unit: "pixelsUnit", _value: isNorm ? b.right * docWidth : b.right },
          },
          angle: { _unit: "angleUnit", _value: 0 },
          delete: Boolean(ops.delete_cropped_pixels),
        },
      ];
    }
    case "straighten":
      return [
        {
          _obj: "rotateEventEnum",
          _target: [{ _ref: "document", _enum: "ordinal", _value: "first" }],
          angle: { _unit: "angleUnit", _value: ops.angle },
        },
      ];
    case "rotate_90_cw":
      return [
        {
          _obj: "rotateEventEnum",
          _target: [{ _ref: "document", _enum: "ordinal", _value: "first" }],
          angle: { _unit: "angleUnit", _value: 90 },
        },
      ];
    case "rotate_90_ccw":
      return [
        {
          _obj: "rotateEventEnum",
          _target: [{ _ref: "document", _enum: "ordinal", _value: "first" }],
          angle: { _unit: "angleUnit", _value: -90 },
        },
      ];
    case "rotate_180":
      return [
        {
          _obj: "rotateEventEnum",
          _target: [{ _ref: "document", _enum: "ordinal", _value: "first" }],
          angle: { _unit: "angleUnit", _value: 180 },
        },
      ];
    case "flip_horizontal":
      return [
        {
          _obj: "flip",
          _target: [{ _ref: "document", _enum: "ordinal", _value: "first" }],
          axis: { _enum: "orientation", _value: "horizontal" },
        },
      ];
    case "flip_vertical":
      return [
        {
          _obj: "flip",
          _target: [{ _ref: "document", _enum: "ordinal", _value: "first" }],
          axis: { _enum: "orientation", _value: "vertical" },
        },
      ];
    default:
      throw new Error(`Unsupported canvas_transform op: ${ops.op}`);
  }
}

function buildHistorySnapshotDescriptors(ops) {
  if (ops.op === "create") {
    return [
      {
        _obj: "make",
        _target: [{ _ref: "snapshotClass" }],
        from: { _ref: "historyState", _property: "currentHistoryState" },
        name: ops.name,
      },
    ];
  }
  if (ops.op === "revert") {
    if (ops.name) {
      return [{ _obj: "select", _target: [{ _ref: "snapshotClass", _name: ops.name }] }];
    }
    return [{ _obj: "select", _target: [{ _ref: "historyState", _index: ops.state_index + 1 }] }];
  }
  throw new Error(`Unsupported history_snapshot op: ${ops.op}`);
}

function buildBlendIfDescriptors(ops) {
  const ch = ops.channel || "gray";
  const src = ops.this_layer || { black_min: 0, black_max: 0, white_min: 255, white_max: 255 };
  const dst = ops.underlying_layer || { black_min: 0, black_max: 0, white_min: 255, white_max: 255 };
  return [
    {
      _obj: "set",
      _target: [{ _ref: "layer", _id: ops.layer_id }],
      to: {
        _obj: "layer",
        blendRange: [
          {
            _obj: "blendRange",
            channel: { _ref: "channel", _enum: "channel", _value: ch },
            srcBlackMin: src.black_min,
            srcBlackMax: src.black_max,
            srcWhiteMin: src.white_min,
            srcWhiteMax: src.white_max,
            destBlackMin: dst.black_min,
            destBlackMax: dst.black_max,
            destWhiteMin: dst.white_min,
            destWhiteMax: dst.white_max,
          },
        ],
      },
    },
  ];
}

function buildSpotHealDescriptors(ops, docWidth, docHeight) {
  const w = Number(docWidth) || 1000;
  const h = Number(docHeight) || 1000;
  const maxDim = Math.max(w, h);
  const steps = [];
  const spots = ops.spots || [];
  spots.forEach((spot, idx) => {
    const cx = spot.x * w;
    const cy = spot.y * h;
    const r = Math.max(2, spot.radius * maxDim);
    steps.push({
      _obj: idx === 0 ? "set" : "addTo",
      _target: [{ _ref: "channel", _property: "selection" }],
      to: {
        _obj: "ellipse",
        top: { _unit: "pixelsUnit", _value: Math.max(0, cy - r) },
        left: { _unit: "pixelsUnit", _value: Math.max(0, cx - r) },
        bottom: { _unit: "pixelsUnit", _value: Math.min(h, cy + r) },
        right: { _unit: "pixelsUnit", _value: Math.min(w, cx + r) },
      },
      antiAlias: true,
    });
  });
  if ((ops.feather_px ?? 2.0) > 0) {
    steps.push({
      _obj: "feather",
      radius: { _unit: "pixelsUnit", _value: ops.feather_px ?? 2.0 },
    });
  }
  steps.push({
    _obj: "fill",
    using: { _enum: "fillContents", _value: "contentAware" },
    opacity: { _unit: "percentUnit", _value: 100 },
    mode: { _enum: "blendMode", _value: "normal" },
    contentAwareColorAdaptationFill: true,
    sampleAllLayers: true,
  });
  steps.push({
    _obj: "set",
    _target: [{ _ref: "channel", _property: "selection" }],
    to: { _enum: "ordinal", _value: "none" },
  });
  return steps;
}

module.exports = {
  ACR_DESCRIPTOR_KEYS,
  PHOTO_FILTER_RGB,
  computeLayerDigest,
  buildAdjustmentPayload,
  buildAdjustmentCreateDescriptors,
  buildAdjustmentUpdateDescriptors,
  buildAcrFilterDescriptors,
  buildSelectionDescriptors,
  buildMaskDescriptors,
  buildBlendIfDescriptors,
  buildSpotHealDescriptors,
  buildCanvasTransformDescriptors,
  buildHistorySnapshotDescriptors,
};
