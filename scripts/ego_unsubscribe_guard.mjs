// Bound a single owned Ego Lite page to the origin of the page it shows. The
// page starts on the approved entry; when the top-level page itself moves to
// another site (a redirect or link from the entry), the boundary moves with it
// (Derek 2026-12-10). Everything else stays bound to the current page's origin.
const documentPolicy = [
  "sandbox allow-scripts allow-same-origin allow-forms",
  "default-src 'self'",
  "script-src 'self' 'unsafe-inline' 'unsafe-eval'",
  "style-src 'self' 'unsafe-inline'",
  "connect-src 'self'",
  "form-action 'self'",
  "base-uri 'self'",
  "frame-src 'none'",
  "object-src 'none'",
  "worker-src 'none'",
].join("; ");

function originOf(value) {
  try {
    const url = new URL(value);
    if ((url.protocol === "https:" || url.protocol === "http:") && !url.username && !url.password) {
      return url.origin;
    }
  } catch {
    // A non-web address cannot be routed through this page.
  }
  return null;
}

async function releaseRequest(page, event, origin) {
  const { requestId, request, resourceType, responseStatusCode, responseHeaders, responseErrorReason } = event;
  const headers = responseHeaders ?? [];
  const attachment = headers.some(({ name, value }) =>
    name.toLowerCase() === "content-disposition" && /^attachment(?:\s*;|\s*$)/i.test(value.trim()));
  if (originOf(request.url) !== origin || attachment || responseErrorReason) {
    await page.cdp("Fetch.failRequest", { requestId, errorReason: responseErrorReason ? "Failed" : "BlockedByClient" });
    return;
  }
  if (responseStatusCode !== undefined) {
    if (resourceType !== "Document" || [204, 205, 301, 302, 303, 304, 307, 308].includes(responseStatusCode)) {
      await page.cdp("Fetch.continueRequest", { requestId });
      return;
    }
    const response = await page.cdp("Fetch.getResponseBody", { requestId });
    if (typeof response.body !== "string") throw new Error("Ego unsubscribe document body is unavailable");
    const body = response.base64Encoded ? response.body : Buffer.from(response.body, "utf8").toString("base64");
    // Supply the body explicitly: the installed Ego Lite browser ignores the
    // replacement CSP on this path when fulfillRequest has no explicit body.
    await page.cdp("Fetch.fulfillRequest", {
      requestId,
      responseCode: responseStatusCode,
      body,
      responseHeaders: [
        ...headers.filter(({ name }) => !["content-encoding", "content-length", "transfer-encoding"].includes(name.toLowerCase())),
        { name: "Content-Security-Policy", value: documentPolicy },
        { name: "X-DNS-Prefetch-Control", value: "off" },
      ],
    });
    return;
  }
  await page.cdp("Fetch.continueRequest", {
    requestId,
    ...(["Document", "Fetch", "XHR"].includes(resourceType) ? { interceptResponse: true } : {}),
  });
}

export async function installEgoUnsubscribeGuard(page, entry) {
  let origin = originOf(entry);
  if (!origin) throw new Error("Ego unsubscribe entry has no web origin");
  if (await page.url() !== "about:blank") throw new Error("Ego unsubscribe requires an owned blank page");

  const mainFrame = (await page.cdp("Page.getFrameTree"))?.frameTree?.frame?.id;
  await page.cdp("Page.enable");
  await page.cdp("Network.setBypassServiceWorker", { bypass: true });
  await page.cdp("Network.setCacheDisabled", { cacheDisabled: true });
  await page.cdp("Fetch.enable", { patterns: [{ urlPattern: "*", requestStage: "Request" }] });

  let active = true;
  let url = "about:blank";
  let navigation = 0;
  let ready = true;
  let blockedNavigation = false;
  let failureCode = "event_stream_failed";
  const receipts = [];

  let pageClosed;
  const closePage = () => {
    active = false;
    pageClosed ??= page.close();
    return pageClosed;
  };
  const guard = (async () => {
    try {
      while (active) {
        for (const { method, params } of await page.events()) {
          if (!active) break;
          if (method === "Page.frameNavigated" && !params.frame.parentId) {
            url = params.frame.url;
            navigation += 1;
            ready = false;
          } else if (method === "Page.domContentEventFired") {
            ready = true;
          } else if (method === "Fetch.requestPaused") {
            const { request, resourceType, responseStatusCode, frameId } = params;
            const target = originOf(request.url);
            if (resourceType === "Document" && responseStatusCode === undefined
                && mainFrame && frameId === mainFrame && target && target !== origin) {
              origin = target;
            }
            const sameOrigin = target === origin;
            if (resourceType === "Document" && !sameOrigin) blockedNavigation = true;
            try {
              await releaseRequest(page, params, origin);
            } catch (error) {
              // Chromium can cancel a background request before we process its pause.
              // An expired interception has no request to release and yields no receipt.
              if (resourceType !== "Document" && error?.message === "Invalid InterceptionId.") continue;
              failureCode = resourceType === "Document"
                ? "document_interception_failed" : "resource_interception_failed";
              throw error;
            }
            if (sameOrigin && responseStatusCode === 204 && receipts.length < 32) {
              receipts.push({ url: request.url, method: request.method, status: responseStatusCode });
            }
          }
        }
        if (active) await new Promise((resolve) => setTimeout(resolve, 20));
      }
    } catch {
      // The browser page must disappear if the event stream can no longer enforce its boundary.
      await closePage();
    }
  })();
  guard.catch(() => {}); // Report closure failure to the owning call through close().

  function assertActive() {
    if (!active) {
      const error = new Error("Ego unsubscribe browser guard stopped");
      error.code = failureCode;
      throw error;
    }
  }

  return {
    assertActive,
    readSignals() {
      assertActive();
      return { url, origin, navigation, ready, blockedNavigation, receipts: receipts.splice(0) };
    },
    async dispatchNavigation(target) {
      assertActive();
      if (originOf(target) !== origin) throw new Error("Ego unsubscribe navigation changed origin");
      const { frameTree } = await page.cdp("Page.getFrameTree");
      const { executionContextId } = await page.cdp("Page.createIsolatedWorld", {
        frameId: frameTree.frame.id,
        worldName: "ceo-email-unsubscribe-navigation",
        grantUniveralAccess: false,
      });
      // The installed SDK serializes requests on a Page. Page.navigate waits
      // for the very Fetch continuation that the event loop still needs to send.
      const result = await page.cdp("Runtime.callFunctionOn", {
        functionDeclaration: "function (url) { setTimeout(() => location.assign(url), 100); return true; }",
        executionContextId,
        arguments: [{ value: target }],
        awaitPromise: false,
        returnByValue: true,
        userGesture: false,
      });
      if (result.exceptionDetails || result.result?.value !== true) {
        throw new Error("Ego unsubscribe navigation was not scheduled");
      }
    },
    async close() {
      await closePage();
      await guard;
    },
  };
}
