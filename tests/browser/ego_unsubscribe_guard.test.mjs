import assert from "node:assert/strict";
import test from "node:test";
import { installEgoUnsubscribeGuard } from "../../scripts/ego_unsubscribe_guard.mjs";

const entry = "https://newsletter.example/optout?id=synthetic";

function paused(requestId, url, resourceType, result = {}) {
  return { method: "Fetch.requestPaused", params: { requestId, request: { url }, resourceType, ...result } };
}

function fakePage() {
  const queue = [];
  const calls = [];
  return {
    queue, calls,
    async url() { return "about:blank"; },
    async events() { return queue.splice(0); },
    async cdp(method, params) {
      calls.push([method, params]);
      if (method === "Fetch.getResponseBody") return { body: "<p>provider body</p>", base64Encoded: false };
    },
    async close() { calls.push(["close"]); },
  };
}

async function waitForCall(page, predicate) {
  const end = Date.now() + 1000;
  while (Date.now() < end) {
    const found = page.calls.find(predicate);
    if (found) return found;
    await new Promise((resolve) => setTimeout(resolve, 2));
  }
  assert.fail("browser command did not run");
}

test("guards the fresh page before allowing same-origin requests", async () => {
  const page = fakePage();
  const guard = await installEgoUnsubscribeGuard(page, entry);
  try {
    assert.ok(page.calls.some(([method, params]) =>
      method === "Network.setBypassServiceWorker" && params.bypass));
    page.queue.push(
      paused("foreign-fetch", "https://lookalike.example/optout", "Fetch"),
      paused("foreign-port", "https://newsletter.example:444/optout", "Document"),
      paused("same-document", entry, "Document"),
      paused("same-fetch", "https://newsletter.example/preferences", "Fetch"),
    );
    for (const requestId of ["foreign-fetch", "foreign-port"]) {
      assert.deepEqual((await waitForCall(page, ([method, params]) =>
        method === "Fetch.failRequest" && params?.requestId === requestId))[1],
      { requestId, errorReason: "BlockedByClient" });
    }
    assert.deepEqual((await waitForCall(page, ([method, params]) =>
      method === "Fetch.continueRequest" && params?.requestId === "same-document"))[1],
    { requestId: "same-document", interceptResponse: true });
    assert.deepEqual((await waitForCall(page, ([method, params]) =>
      method === "Fetch.continueRequest" && params?.requestId === "same-fetch"))[1],
    { requestId: "same-fetch", interceptResponse: true });
  } finally {
    await guard.close();
  }
  assert.equal(page.calls.at(-1)[0], "close");
});

test("applies the browser sandbox before a document can open popups or submit off-origin", async () => {
  const page = fakePage();
  const guard = await installEgoUnsubscribeGuard(page, entry);
  try {
    const original = { name: "Content-Security-Policy", value: "frame-ancestors 'none'" };
    page.queue.push(paused("document", entry, "Document", {
      responseStatusCode: 200, responseHeaders: [original],
    }));
    const [, result] = await waitForCall(page, ([method]) => method === "Fetch.fulfillRequest");
    assert.equal(result.responseCode, 200);
    assert.equal(Buffer.from(result.body, "base64").toString(), "<p>provider body</p>");
    assert.deepEqual(result.responseHeaders[0], original);
    const policy = result.responseHeaders
      .filter(({ name }) => name.toLowerCase() === "content-security-policy")
      .at(-1).value;
    assert.match(policy, /sandbox allow-scripts allow-same-origin allow-forms;/);
    assert.match(policy, /form-action 'self'/);
    assert.match(policy, /connect-src 'self'/);
    assert.doesNotMatch(policy, /allow-popups|allow-downloads/);
  } finally {
    await guard.close();
  }
});

test("blocks document attachments and rejects installation on an already navigated tab", async () => {
  const occupied = fakePage();
  occupied.url = async () => entry;
  await assert.rejects(installEgoUnsubscribeGuard(occupied, entry), /blank/);
  assert.deepEqual(occupied.calls, []);

  const page = fakePage();
  const guard = await installEgoUnsubscribeGuard(page, entry);
  try {
    page.queue.push(paused("attachment", entry, "Document", {
      responseStatusCode: 200, responseHeaders: [{ name: "Content-Disposition", value: "attachment" }],
    }));
    await waitForCall(page, ([method, params]) =>
      method === "Fetch.failRequest" && params?.requestId === "attachment");
  } finally {
    await guard.close();
  }
});

test("dispatches navigation without waiting on the session that services Fetch events", async () => {
  const page = fakePage();
  const cdp = page.cdp;
  page.cdp = async (method, params) => {
    await cdp(method, params);
    if (method === "Page.getFrameTree") return { frameTree: { frame: { id: "main" } } };
    if (method === "Page.createIsolatedWorld") return { executionContextId: 2 };
    if (method === "Runtime.callFunctionOn") return { result: { value: true } };
  };
  const guard = await installEgoUnsubscribeGuard(page, entry);
  try {
    await assert.rejects(guard.dispatchNavigation("https://foreign.example/optout"), /origin/);
    assert.ok(!page.calls.some(([method]) => method === "Runtime.callFunctionOn"));
    await guard.dispatchNavigation(entry);
    const [, params] = page.calls.find(([method]) => method === "Runtime.callFunctionOn");
    assert.equal(params.executionContextId, 2);
    assert.deepEqual(params.arguments, [{ value: entry }]);
    assert.equal(params.awaitPromise, false);
    assert.match(params.functionDeclaration, /setTimeout/);
    assert.ok(!page.calls.some(([method]) => method === "Page.navigate"));
  } finally {
    await guard.close();
  }
});

test("releases only the observed document and publishes exact native form status", async () => {
  const page = fakePage();
  const guard = await installEgoUnsubscribeGuard(page, entry);
  try {
    page.queue.push(
      { method: "Page.frameNavigated", params: { frame: { id: "root", url: entry } } },
      { method: "Page.domContentEventFired", params: {} },
      paused("submit-response", entry, "Document", {
        request: { url: entry, method: "POST" }, responseStatusCode: 204, responseHeaders: [],
      }),
    );
    await waitForCall(page, ([method, params]) =>
      method === "Fetch.continueRequest" && params?.requestId === "submit-response");
    const state = guard.readSignals();
    assert.equal(state.url, entry);
    assert.equal(state.navigation, 1);
    assert.equal(state.ready, true);
    assert.deepEqual(state.receipts, [{ url: entry, method: "POST", status: 204 }]);
    assert.deepEqual(guard.readSignals().receipts, []);
  } finally {
    await guard.close();
  }
});

test("the boundary follows the top-level page to another site, and only that page", async () => {
  const page = fakePage();
  const cdp = page.cdp;
  page.cdp = async (method, params) => {
    const value = await cdp(method, params);
    if (method === "Page.getFrameTree") return { frameTree: { frame: { id: "main" } } };
    return value;
  };
  const guard = await installEgoUnsubscribeGuard(page, entry);
  const moved = "https://preferences.mailer.example/manage?id=synthetic";
  try {
    page.queue.push(
      { method: "Fetch.requestPaused", params: { requestId: "child", frameId: "child", request: { url: "https://ads.example/" }, resourceType: "Document" } },
    );
    await waitForCall(page, ([method, params]) => method === "Fetch.failRequest" && params?.requestId === "child");
    assert.equal(guard.readSignals().blockedNavigation, true);
  } finally {
    await guard.close();
  }

  const second = fakePage();
  const secondCdp = second.cdp;
  second.cdp = async (method, params) => {
    const value = await secondCdp(method, params);
    if (method === "Page.getFrameTree") return { frameTree: { frame: { id: "main" } } };
    return value;
  };
  const following = await installEgoUnsubscribeGuard(second, entry);
  try {
    second.queue.push(
      { method: "Fetch.requestPaused", params: { requestId: "redirected", frameId: "main", request: { url: moved }, resourceType: "Document" } },
      paused("new-site-fetch", "https://preferences.mailer.example/api/state", "Fetch"),
      paused("old-site-fetch", "https://newsletter.example/preferences", "Fetch"),
    );
    assert.deepEqual((await waitForCall(second, ([method, params]) =>
      method === "Fetch.continueRequest" && params?.requestId === "redirected"))[1],
    { requestId: "redirected", interceptResponse: true });
    await waitForCall(second, ([method, params]) =>
      method === "Fetch.continueRequest" && params?.requestId === "new-site-fetch");
    await waitForCall(second, ([method, params]) =>
      method === "Fetch.failRequest" && params?.requestId === "old-site-fetch");
    const state = following.readSignals();
    assert.equal(state.blockedNavigation, false);
    assert.equal(state.origin, "https://preferences.mailer.example");
  } finally {
    await following.close();
  }
});

test("keeps the page open after a cancelled background interception without recording a receipt", async () => {
  const page = fakePage();
  const cdp = page.cdp;
  page.cdp = async (method, params) => {
    const result = await cdp(method, params);
    if (method === "Fetch.continueRequest" && params?.requestId === "cancelled") {
      throw new Error("Invalid InterceptionId.");
    }
    return result;
  };
  const guard = await installEgoUnsubscribeGuard(page, entry);
  try {
    const response = { request: { url: entry, method: "POST" }, responseStatusCode: 204 };
    page.queue.push(
      paused("cancelled", entry, "XHR", response),
      paused("received", entry, "Fetch", response),
    );
    await waitForCall(page, ([method, params]) =>
      method === "Fetch.continueRequest" && params?.requestId === "received");
    assert.deepEqual(guard.readSignals().receipts, [{ url: entry, method: "POST", status: 204 }]);
    assert.ok(!page.calls.some(([method]) => method === "close"));
  } finally {
    await guard.close();
  }
});

test("still closes the page when interception of a document or a live background request fails", async () => {
  for (const [resourceType, message, code] of [
    ["Document", "Invalid InterceptionId.", "document_interception_failed"],
    ["XHR", "Browser transport closed", "resource_interception_failed"],
  ]) {
    const page = fakePage();
    const cdp = page.cdp;
    page.cdp = async (method, params) => {
      const result = await cdp(method, params);
      if (method === "Fetch.continueRequest") throw new Error(message);
      return result;
    };
    const guard = await installEgoUnsubscribeGuard(page, entry);
    try {
      page.queue.push(paused("failed", entry, resourceType));
      await waitForCall(page, ([method]) => method === "close");
      assert.throws(() => guard.readSignals(), {code});
    } finally {
      await guard.close();
    }
  }
});

test("reports the event stream failure without exposing the underlying diagnostic", async () => {
  const page = fakePage();
  page.events = async () => { throw new Error(entry); };
  const guard = await installEgoUnsubscribeGuard(page, entry);
  try {
    await waitForCall(page, ([method]) => method === "close");
    assert.throws(() => guard.readSignals(), {code: "event_stream_failed", message: "Ego unsubscribe browser guard stopped"});
  } finally {
    await guard.close();
  }
});
