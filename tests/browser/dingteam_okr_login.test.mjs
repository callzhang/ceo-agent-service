import assert from "node:assert/strict";
import test from "node:test";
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
