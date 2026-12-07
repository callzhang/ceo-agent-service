// Execute service actions in one tab in an already-open Ego Lite workspace.
const { createConnection } = await import("node:net");
const { createInterface } = await import("node:readline");
const channel = createConnection({path: sessionConfig.socketPath});
const frames = createInterface({input: channel, crlfDelay: Infinity});

const {openOwnedTab} = await import(sessionConfig.tabModule);
const sdk = {listTaskSpaces, claimTaskSpace, taskSpace};
let owned;
let keepPage = false;
let page;
async function open() {
  owned = await openOwnedTab(sessionConfig.spaceId, sdk);
  page = owned.page;
  await page.cdp("Emulation.setLocaleOverride", {locale: "zh-CN"});
}

async function close() {
  const tab = owned;
  owned = undefined;
  if (tab) await tab.close({keepPage});
}

const frameSessions = new Map();
let commandId = 0;
async function childCall(frameId, method, params) {
  if (!frameSessions.has(frameId)) {
    const {sessionId} = await page.cdp("Target.attachToTarget", {targetId: frameId, flatten: false});
    frameSessions.set(frameId, sessionId);
  }
  const sessionId = frameSessions.get(frameId);
  const id = ++commandId;
  await page.cdp("Target.sendMessageToTarget", {
    sessionId, message: JSON.stringify({id, method, params}),
  });
  const deadline = Date.now() + 5000;
  while (Date.now() < deadline) {
    for (const event of await page.events()) {
      if (event.method !== "Target.receivedMessageFromTarget" || event.params.sessionId !== sessionId) continue;
      const reply = JSON.parse(event.params.message);
      if (reply.id !== id) continue;
      if (reply.error) throw Error(reply.error.message);
      return reply.result;
    }
    await page.waitForTimeout(25);
  }
  throw Error("The preview frame did not answer its browser command");
}

async function previewPages(selector) {
  const {root} = await page.cdp("DOM.getDocument", {depth: -1, pierce: true});
  const documents = [root];
  for (const document of documents) {
    const {nodeIds} = await page.cdp("DOM.querySelectorAll", {nodeId: document.nodeId, selector});
    if (nodeIds.length) return nodeIds.map(nodeId => ({nodeId}));
    const visit = [...(document.children || [])];
    for (const child of visit) {
      if (child.contentDocument) {
        documents.push(child.contentDocument);
      } else if (child.frameId && child.nodeName === "IFRAME") {
        const {root: frameRoot} = await childCall(child.frameId, "DOM.getDocument", {depth: 0});
        const {nodeIds: frameNodes} = await childCall(child.frameId, "DOM.querySelectorAll", {nodeId: frameRoot.nodeId, selector});
        if (frameNodes.length) {
          return frameNodes.map(nodeId => ({nodeId, frameId: child.frameId, frameOwner: child.nodeId}));
        }
      }
      visit.push(...(child.children || []));
    }
  }
  return [];
}

async function capturePreview({nodeId, frameId, frameOwner}) {
  const cdp = (method, params) => frameId ? childCall(frameId, method, params) : page.cdp(method, params);
  if (frameOwner) await page.cdp("DOM.scrollIntoViewIfNeeded", {nodeId: frameOwner});
  await cdp("DOM.scrollIntoViewIfNeeded", {nodeId});
  await page.waitForTimeout(1500);
  const {model} = await cdp("DOM.getBoxModel", {nodeId});
  const [left, top, , , right, bottom] = model.border;
  const [offsetX, offsetY] = frameOwner
    ? (await page.cdp("DOM.getBoxModel", {nodeId: frameOwner})).model.content
    : [0, 0];
  const {cssVisualViewport} = await page.cdp("Page.getLayoutMetrics");
  const {data} = await page.cdp("Page.captureScreenshot", {
    format: "png", captureBeyondViewport: true,
    clip: {
      x: left + offsetX + cssVisualViewport.pageX,
      y: top + offsetY + cssVisualViewport.pageY,
      width: right - left, height: bottom - top, scale: 2,
    },
  });
  return data;
}

async function dispatch(request) {
  switch (request.op) {
    case "open": return open();
    case "openDingteam": {
      const {openDingteam, keepDingteamLogin} = await import(sessionConfig.dingteamLoginModule);
      const status = await openDingteam(page, request.url);
      if (status === "login_required") keepPage = await keepDingteamLogin(owned);
      return status;
    }
    case "goto": return page.goto(request.url, {timeout: request.timeout, waitUntil: "domcontentloaded"});
    case "url": return page.url();
    case "title": return page.title();
    case "evaluate": {
      const callback = new Function("argument", "return (" + request.expression + ")(argument)");
      return page.evaluate(callback, request.argument);
    }
    case "click": return page.click(request.selector, {timeout: request.timeout});
    case "fill": return page.fill(request.selector, request.value);
    case "waitForURL": return page.waitForURL(request.pattern, {timeout: request.timeout});
    case "previewPages": return previewPages(request.selector);
    case "capturePreview": return capturePreview(request.node);
    default: throw Error("Unsupported Ego Lite service page operation");
  }
}

try {
  for await (const frame of frames) {
    const request = JSON.parse(frame);
    try {
      if (request.op === "close") {
        await close();
        channel.end('{"ok":true}\n');
        break;
      }
      const value = await dispatch(request);
      channel.write(JSON.stringify({ok: true, value}) + "\n");
    } catch {
      channel.write('{"ok":false}\n');
    }
  }
} finally {
  try { await close(); }
  finally { channel.destroy(); }
}
