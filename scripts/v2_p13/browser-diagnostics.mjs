import { constants } from "node:fs";
import { open } from "node:fs/promises";
import { createHash } from "node:crypto";

class HttpAssertion extends Error {
  constructor(status) {
    super("Unexpected HTTP status");
    this.status = status;
  }
}

export const KEYBOARD_CASE = "A11Y keyboard-only project, editor, settings, conversation and notification journey";
export const KEYBOARD_STAGES = Object.freeze([
  "palette_activation", "palette_focus", "palette_query", "palette_selection", "project_switch",
  "quick_open_search", "root_ready", "result_selection", "editor_focus", "editor_input",
  "disk_save", "editor_tab_mode", "settings_search", "settings_category", "settings_category_focus",
  "preference_update", "save_focus_restore", "conversation_create", "composer_focus",
  "project_return", "notification_navigation",
]);
const ROLES = new Set(["search", "editor", "result", "settings", "button", "composer", "none"]);
const ACTIONS = new Set(["switch_project", "quick_open", "settings", "conversation", "return_project", "notifications", "none"]);
const TARGET_LOSS = new Set(["page_closed", "page_crashed", "context_closed", "browser_disconnected"]);

class StagedBinaryError extends Error {}

// Carry the descriptor we just checked into the spawned process. A path swap
// between verification and exec cannot change the selected executable.
export async function launchFactory(path, proof, launch) {
  if (proof === undefined) return launch(path, []);
  let file;
  try {
    const identity = JSON.parse(proof);
    const limit = identity.bytes;
    if (process.platform !== "linux" || !Number.isSafeInteger(limit) || limit < 1 || limit > 150_000_000 ||
        !/^[a-f0-9]{64}$/.test(identity.sha256)) throw new StagedBinaryError();
    file = await open(path, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
    const before = await file.stat({ bigint: true });
    if (!before.isFile() || before.nlink !== 1n || (before.mode & 0o777n) !== 0o500n ||
        before.dev.toString() !== identity.dev || before.ino.toString() !== identity.ino ||
        before.size !== BigInt(limit)) throw new StagedBinaryError();
    const hash = createHash("sha256");
    let count = 0;
    for await (const chunk of file.createReadStream({ start: 0, end: limit, autoClose: false })) {
      count += chunk.length;
      hash.update(chunk);
    }
    const after = await file.stat({ bigint: true });
    if (count !== limit || hash.digest("hex") !== identity.sha256 ||
        ["dev", "ino", "size", "mode", "nlink", "ctimeNs", "mtimeNs"].some(key => before[key] !== after[key])) {
      throw new StagedBinaryError();
    }
  } catch {
    await file?.close();
    throw new StagedBinaryError("Staged diagnostic binary rejected");
  }
  try {
    return launch("/proc/self/fd/3", [file.fd]);
  } finally {
    await file.close();
  }
}

export function keyboardDiagnostic(value) {
  if (!KEYBOARD_STAGES.includes(value?.checkpoint) || !ROLES.has(value.role) ||
      !ACTIONS.has(value.action) || typeof value.focusReached !== "boolean" ||
      !Number.isInteger(value.tabCount) || value.tabCount < 0 || value.tabCount > 180) {
    return undefined;
  }
  return { checkpoint: value.checkpoint, role: value.role, action: value.action,
    focusReached: value.focusReached, tabCount: value.tabCount };
}

export function requireHttpOk(response) {
  if (!response.ok()) {
    const status = response.status();
    throw new HttpAssertion(Number.isInteger(status) && status >= 100 && status <= 599 ? status : null);
  }
}

export function browserFailure(error, keyboard, targetLoss) {
  const result = error instanceof HttpAssertion
    ? { code: "HTTP_STATUS", expected: "2xx", actual: error.status }
    : error instanceof StagedBinaryError ? { code: "STAGED_BINARY_REJECTED" }
    : error?.code === "ERR_ASSERTION" ? { code: "BROWSER_ASSERTION" }
    : TARGET_LOSS.has(targetLoss) ? { code: "BROWSER_TARGET_LOST", lifecycle: targetLoss }
    : { code: "BROWSER_EXECUTION" };
  const diagnostic = keyboardDiagnostic(keyboard);
  if (diagnostic) result.keyboard = diagnostic;
  return result;
}
