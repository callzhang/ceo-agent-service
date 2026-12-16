import assert from "node:assert/strict";
import test from "node:test";
import {runInNewContext} from "node:vm";
import {openDingteam, keepDingteamLogin} from "../../scripts/dingteam_okr_login.mjs";

const entry = "https://dingokr.dingteam.com/web/okr";
const login = "https://login.dingtalk.com/";

function pageAfterRedirect({oneClick, afterClick = login}) {
  let current = entry;
  const calls = [];
  return {
    calls,
    goto: async url => { assert.equal(url, entry); current = login; },
    url: async () => current,
    waitForFunction: async (callback, argument) => {
      if (typeof argument === "object" && !oneClick) throw Error("no one-click button");
      if (callback.toString().includes("location.origin === expected") && current === login) throw Error("login still open");
    },
    evaluate: async (_callback, selectors) => oneClick ? selectors.direct : null,
    click: async selector => { calls.push(selector); current = afterClick; },
  };
}

test("uses the saved DingTalk account once and proceeds when OKR returns", async () => {
  const page = pageAfterRedirect({oneClick: true, afterClick: entry});
  assert.equal(await openDingteam(page, entry), "arrived");
  assert.equal(page.calls.length, 1);
});

test("returns live login to the user when one click cannot finish", async () => {
  const page = pageAfterRedirect({oneClick: true});
  assert.equal(await openDingteam(page, entry), "login_required");
  assert.equal(page.calls.length, 1);
});

test("never clicks when the native one-click control is unavailable", async () => {
  const page = pageAfterRedirect({oneClick: false});
  assert.equal(await openDingteam(page, entry), "login_required");
  assert.deepEqual(page.calls, []);
});

test("avoids retaining a duplicate of the same active login page", async () => {
  const page = {title: async () => "叮当OKR - 钉钉统一身份认证"};
  assert.equal(await keepDingteamLogin({page, otherTabs: async () => []}), true);
  assert.equal(await keepDingteamLogin({
    page, otherTabs: async () => [{title: await page.title(), url: login}],
  }), false);
});

function delayedDingteamPage({returnedToLogin = false, placeholderAfterClick = false, shellStaysBlank = false} = {}) {
  const startup = {mounted: false, url: entry};
  const lane = [startup, {mounted: false, url: login}];
  const calls = [];
  const runtime = new URL("/okr/okr-runtime.fixture.js", entry).href;
  let current = startup;
  return {
    calls,
    goto: async () => { current = lane.shift(); },
    url: async () => current.url,
    waitForFunction: async (callback, argument) => {
      while (true) {
        const passed = runInNewContext("(" + callback.toString() + ")(argument)", {
          argument, URL, location: new URL(current.url),
          performance: {getEntriesByType: () => [{name: runtime}]},
          document: {
            getElementById: id => id === "root-master" && current.mounted
              ? {firstElementChild: {}, innerText: current.placeholder ? "" : "我的OKR"}
              : null,
            querySelectorAll: selector => selector.includes(".module-confirm")
              ? [{getClientRects: () => [1]}] : [],
          },
          getComputedStyle: () => ({visibility: "visible"}),
        });
        if (passed) return;
        if (!lane.length) throw Error("no matching page state arrived");
        current = lane.shift();
      }
    },
    evaluate: async (_callback, argument) => typeof argument === "string"
      ? current.url === argument + "/web/okr" && current.mounted
      : argument.direct,
    click: async selector => {
      calls.push(selector);
      lane.push({mounted: placeholderAfterClick, placeholder: placeholderAfterClick, url: entry});
      if (!shellStaysBlank) {
        lane.push(returnedToLogin ? {mounted: false, url: login} : {mounted: true, url: entry});
      }
    },
  };
}

test("a loaded script waits out the native sign-in before the OKR app mounts", async () => {
  const page = delayedDingteamPage();
  assert.equal(await openDingteam(page, entry), "arrived");
  assert.equal(page.calls.length, 1);
});

test("a callback that returns to DingTalk keeps the native login open", async () => {
  const page = delayedDingteamPage({returnedToLogin: true});
  assert.equal(await openDingteam(page, entry), "login_required");
  assert.equal(page.calls.length, 1);
});

test("an empty mounted shell does not swallow a second native login page", async () => {
  const page = delayedDingteamPage({returnedToLogin: true, placeholderAfterClick: true});
  assert.equal(await openDingteam(page, entry), "login_required");
  assert.equal(page.calls.length, 1);
});

test("a mounted shell that stays blank can still report the provider's read result", async () => {
  const page = delayedDingteamPage({placeholderAfterClick: true, shellStaysBlank: true});
  assert.equal(await openDingteam(page, entry), "arrived");
  assert.equal(page.calls.length, 1);
});
