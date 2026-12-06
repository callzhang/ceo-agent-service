// Runs inside the installed Ego Lite SDK. Only the owning service process uses the private socket.
const { createConnection } = await import("node:net");
const { createInterface } = await import("node:readline");
const { installEgoUnsubscribeGuard } = await import(sessionConfig.guardModule);
const channel = createConnection({ path: sessionConfig.socketPath });
const frames = createInterface({ input: channel, crlfDelay: Infinity });
const methods = new Set([
  "Page.getFrameTree", "Page.createIsolatedWorld", "Page.setDocumentContent", "Page.stopLoading",
  "Runtime.callFunctionOn", "DOM.getDocument", "DOM.querySelector", "DOM.getContentQuads",
  "Input.dispatchMouseEvent", "Input.dispatchKeyEvent", "Input.insertText",
]);

let task;
let page;
let guard;
let keptPages;
async function execute(request) {
  if (request.op === "open" && !task) {
    const space = (await listTaskSpaces()).find(({ id }) => id === sessionConfig.spaceId);
    if (!space || !["agent", "user"].includes(space.ownership)) {
      throw new Error("The configured Ego Lite space is unavailable");
    }
    task = space.ownership === "user" ? await claimTaskSpace(space.id) : await taskSpace(space.id);
    keptPages = space.ownership === "user" ? [] : undefined;
    if (keptPages) {
      for (const tab of await task.tabs()) {
        const retained = tab.label ? task.page(tab.label) : await task.adopt(tab.page);
        keptPages.push(retained.label);
      }
    }
    page = await task.newPage();
    guard = await installEgoUnsubscribeGuard(page, request.entry);
    return;
  }
  guard?.assertActive();
  if (guard && request.op === "readSignals") return guard.readSignals();
  if (guard && request.op === "dispatchNavigation") {
    await guard.dispatchNavigation(request.url);
    return;
  }
  if (guard && request.op === "cdp" && methods.has(request.method)) {
    return await page.cdp(request.method, request.parameters);
  }
  throw new Error("Unsupported operation in the Ego Lite email page");
}

async function releasePage() {
  if (guard) await guard.close();
  else if (page) await page.close();
  if (keptPages) await task.finish({ keep: keptPages });
}

try {
  for await (const frame of frames) {
    const request = JSON.parse(frame);
    try {
      if (request.op === "close") {
        await releasePage();
        page = undefined;
        guard = undefined;
        keptPages = undefined;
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
