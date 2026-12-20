// SparkRay for ComfyUI: the settings panel entries and the price badge on every model node.
import { app } from "../../scripts/app.js";
import { api } from "../../scripts/api.js";

const KEY_SETTING = "SparkRay.ApiKey";
const COST_SETTING = "SparkRay.MaxCostPerRun";
const MASK = "\u2022".repeat(4);
const NODE_PREFIX = "SparkRay_";
const MODEL_DEFAULT = "model default";
const UNIT_SHORT = { second: "s", image: "image", run: "run", "1k characters": "1k chars" };

let prices = null;

function toast(severity, summary, detail, life = 6000) {
  try {
    app.extensionManager.toast.add({ severity, summary, detail, life });
  } catch {
    console[severity === "error" ? "error" : "log"](`[SparkRay] ${summary}: ${detail ?? ""}`);
  }
}

function setSetting(id, value) {
  try {
    return app.extensionManager.setting.set(id, value);
  } catch {
    return app.ui?.settings?.setSettingValue?.(id, value);
  }
}

function getSetting(id) {
  try {
    return app.extensionManager.setting.get(id);
  } catch {
    return app.ui?.settings?.getSettingValue?.(id);
  }
}

// The settings field only ever keeps a masked marker. The key itself lives in the ComfyUI user
// directory on the server, never in comfy.settings.json and never in a workflow.
function maskedLabel(status) {
  if (!status?.configured) return "";
  const where = status.keySource === "env" ? "from SPARKRAY_API_KEY" : "saved";
  return `${MASK} ${status.keyHint.replace("...", "")} (${where})`;
}

async function readJson(response) {
  try {
    return await response.json();
  } catch {
    return {};
  }
}

async function onKeyChange(value, previous) {
  // The settings store calls this once on load with no previous value; that is not an edit.
  if (previous === undefined || value === previous) return;
  const text = String(value ?? "").trim();
  if (text.startsWith(MASK)) return;
  if (!text) {
    const response = await api.fetchApi("/sparkray/api-key", { method: "DELETE", headers: { "X-SparkRay-Settings": "1" } });
    const status = await readJson(response);
    if (status.configured) {
      toast("warn", "SparkRay", "The key set through SPARKRAY_API_KEY stays in use.");
      setSetting(KEY_SETTING, maskedLabel(status));
    } else {
      toast("info", "SparkRay", "API key removed.");
    }
    return;
  }
  const response = await api.fetchApi("/sparkray/api-key", {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-SparkRay-Settings": "1" },
    body: JSON.stringify({ apiKey: text }),
  });
  const result = await readJson(response);
  if (!response.ok || !result.ok) {
    toast("error", "SparkRay key not saved", result.message || `HTTP ${response.status}`);
    // Whatever key was in use before is still in use; show that rather than an empty field.
    setSetting(KEY_SETTING, String(previous ?? "").startsWith(MASK) ? previous : "");
    return;
  }
  setSetting(KEY_SETTING, maskedLabel(result));
  const balance = formatUsd(result.balance?.available, { allowZero: true });
  toast(
    "success",
    "SparkRay connected",
    balance ? `Available balance: ${balance}` : "Key saved. This key cannot read the balance.",
  );
  const refresh = result.catalogRefresh;
  if (refresh?.restartNeeded) {
    const added = refresh.added?.length ?? 0;
    toast(
      "info",
      "SparkRay",
      added > 0
        ? `Restart ComfyUI to load the full model list (${added} more models).`
        : "Restart ComfyUI to load the latest model list.",
      12000,
    );
  }
}

async function onCostChange(value) {
  const amount = Number(value) || 0;
  const response = await api.fetchApi("/sparkray/settings", {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-SparkRay-Settings": "1" },
    body: JSON.stringify({ maxCostPerRun: amount < 0 ? 0 : amount }),
  });
  const result = await readJson(response);
  if (!response.ok) {
    toast("error", "SparkRay", result.message || "Could not save the spending limit.");
  } else if (result.maxCostSource === "env") {
    toast("warn", "SparkRay", "SPARKRAY_MAX_COST_PER_RUN is set on the server, so that limit stays in use.");
  }
}

// -- Price badge -----------------------------------------------------------

// A missing or unparseable amount, or a zero price, is no price at all: return "" rather than "$0".
// A balance may really be zero, so it passes allowZero.
function formatUsd(value, { allowZero = false } = {}) {
  if (value === null || value === undefined || String(value).trim() === "") return "";
  const number = Number(value);
  if (!Number.isFinite(number) || number < 0 || (number === 0 && !allowZero)) return "";
  let text = String(value).trim();
  if (!/^\d+(\.\d+)?$/.test(text)) return "";
  if (!text.includes(".")) text = `${text}.00`;
  const [whole, fraction] = text.split(".");
  const trimmed = fraction.replace(/0+$/, "");
  return `$${whole}.${trimmed.padEnd(2, "0")}`;
}

function keyValue(value) {
  if (typeof value === "boolean") return value ? "true" : "false";
  return String(value);
}

// Go's url.QueryEscape, which the platform applies to every value in a multi-part key.
function queryEscape(value) {
  return encodeURIComponent(value)
    .replace(/[!'()*]/g, (c) => `%${c.charCodeAt(0).toString(16).toUpperCase()}`)
    .replace(/%20/g, "+");
}

// Mirrors pricing.variant_key in Python, which mirrors the platform's own rule.
function variantKey(spec, node) {
  const widgets = Object.fromEntries((node.widgets ?? []).map((w) => [w.name, w.value]));
  const omit = spec.omitDefaults ?? {};
  const parts = [];
  for (const name of [...(spec.fields ?? [])].sort()) {
    let value;
    const target = spec.presence?.[name];
    if (target !== undefined) {
      const connected = (node.inputs ?? []).some(
        (input) => input.link != null && (input.name === target || input.name.startsWith(`${target}.`)),
      );
      value = keyValue(connected);
    } else if (name in widgets && widgets[name] !== MODEL_DEFAULT) {
      const shown = keyValue(widgets[name]);
      value = spec.labels?.[name]?.[shown] ?? shown;
    } else if (spec.defaults && name in spec.defaults) {
      value = spec.defaults[name];
    } else {
      continue;
    }
    if (name in omit && omit[name] === value) continue;
    parts.push([name, value]);
  }
  if (parts.length === 1 && !(parts[0][0] in omit)) return parts[0][1];
  return parts.map(([name, value]) => `${name}=${queryEscape(value)}`).join(";");
}

function priceText(node) {
  const spec = prices?.[node.comfyClass ?? node.type];
  if (!spec) return "";
  const unit = UNIT_SHORT[spec.unit] ?? spec.unit;
  const price = formatUsd(spec.table?.[variantKey(spec, node)]);
  if (spec.publicList) return price ? `List ${price}/${unit}` : "Quote required";
  if (price) return `${spec.approximate ? "~" : ""}${price}/${unit}`;
  const from = formatUsd(spec.from);
  return from ? `from ${from}/${unit}` : "";
}

function attachBadge(node) {
  const type = node.comfyClass ?? node.type ?? "";
  if (!type.startsWith(NODE_PREFIX) || node.__sparkrayBadge) return;
  const Badge = window.LGraphBadge;
  if (!Badge || !Array.isArray(node.badges)) return;
  node.__sparkrayBadge = true;
  node.badges.push(
    () => new Badge({ text: priceText(node), fgColor: "#E9FF70", bgColor: "#26291c" }),
  );
}

app.registerExtension({
  name: "SparkRay.Comfy",
  settings: [
    {
      id: KEY_SETTING,
      category: ["SparkRay", "Account", "API key"],
      name: "API key",
      tooltip:
        "Paste a key from sparkray.ai/console/keys. It is stored in the ComfyUI user folder on " +
        "this machine, never in workflows or image metadata. Clear the field to remove it.",
      type: "text",
      defaultValue: "",
      attrs: { placeholder: "sk-sr-..." },
      onChange: (value, previous) => {
        onKeyChange(value, previous).catch((error) => toast("error", "SparkRay", String(error)));
      },
    },
    {
      id: COST_SETTING,
      category: ["SparkRay", "Spending", "Max cost per run"],
      name: "Max cost per run (USD)",
      tooltip:
        "Required before any paid run. Each run is quoted first (free); a run whose quoted worst case " +
        "is above this is not submitted, and nothing is charged. While this is 0, runs are quoted " +
        "and stopped without being submitted.",
      type: "number",
      defaultValue: 0,
      attrs: { min: 0, step: 0.5 },
      onChange: (value) => {
        onCostChange(value).catch((error) => toast("error", "SparkRay", String(error)));
      },
    },
  ],

  async setup() {
    try {
      const response = await api.fetchApi("/sparkray/prices");
      prices = await readJson(response);
      app.graph?.setDirtyCanvas?.(true, true);
    } catch (error) {
      console.warn("[SparkRay] price list unavailable", error);
    }
    try {
      const status = await readJson(await api.fetchApi("/sparkray/status"));
      const shown = String(getSetting(KEY_SETTING) ?? "");
      const expected = maskedLabel(status);
      if (shown !== expected && (status.configured || shown.startsWith(MASK))) {
        await setSetting(KEY_SETTING, expected);
      }
      if (status.configured && status.maxCostSource === "none") {
        toast(
          "info",
          "SparkRay",
          "Set Settings > SparkRay > Max cost per run before running a SparkRay node. Until then, " +
            "nodes show the quoted price and stop without submitting.",
          12000,
        );
      }
    } catch (error) {
      console.warn("[SparkRay] status unavailable", error);
    }
  },

  nodeCreated(node) {
    attachBadge(node);
  },

  loadedGraphNode(node) {
    attachBadge(node);
  },
});
