// Runs inside the installed Ego Lite SDK. Only the owning service process uses the private socket.
const { createConnection } = await import("node:net");
const { createInterface } = await import("node:readline");
const { installEgoUnsubscribeGuard } = await import(sessionConfig.guardModule);
const {openOwnedTab} = await import(sessionConfig.tabModule);
const channel = createConnection({ path: sessionConfig.socketPath });
const frames = createInterface({ input: channel, crlfDelay: Infinity });
const methods = new Set([
  "Page.getFrameTree", "Page.createIsolatedWorld", "Page.setDocumentContent", "Page.stopLoading",
  "Runtime.callFunctionOn", "DOM.getDocument", "DOM.querySelector", "DOM.getContentQuads",
  "Input.dispatchMouseEvent", "Input.dispatchKeyEvent", "Input.insertText",
]);

let owned;
let guard;
async function execute(request) {
  if (request.op === "open" && !owned) {
    owned = await openOwnedTab(sessionConfig.spaceId, {listTaskSpaces, claimTaskSpace, taskSpace});
    guard = await installEgoUnsubscribeGuard(owned.page, request.entry);
    return;
  }
  guard?.assertActive();
  if (guard && request.op === "readSignals") return guard.readSignals();
  if (guard && request.op === "dispatchNavigation") {
    await guard.dispatchNavigation(request.url);
    return;
  }
  if (guard && request.op === "cdp" && methods.has(request.method)) {
    return await owned.page.cdp(request.method, request.parameters);
  }
  throw new Error("Unsupported operation in the Ego Lite email page");
}

async function releasePage() {
  const tab = owned;
  owned = undefined;
  // The existing guard owns shutdown for a page it has started.
  const activeGuard = guard;
  guard = undefined;
  try {
    if (activeGuard) await activeGuard.close();
  } finally {
    if (tab) await tab.close({pageClosed: Boolean(activeGuard)});
  }
}

try {
  for await (const frame of frames) {
    const request = JSON.parse(frame);
    try {
      if (request.op === "close") {
        await releasePage();
        channel.end('{"ok":true}\n');
        break;
      }
      const value = await execute(request);
      channel.write(JSON.stringify({ ok: true, value }) + "\n");
    } catch {
      channel.write('{"ok":false}\n');
    }
  }
} finally {
  try {
    await releasePage();
  } finally {
    channel.destroy();
  }
}
