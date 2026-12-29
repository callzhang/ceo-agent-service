import assert from "node:assert/strict";
import test from "node:test";
import {openOwnedTab} from "../../scripts/ego_owned_tab.mjs";

function blankPage() {
  let url = "chrome://new-tab-page/";
  return {label: "p1", url: async () => url, goto: async next => { url = next; }};
}

function space(events, page = blankPage()) {
  return {
    pages: async () => [page],
    newPage: async () => assert.fail("a new space already has p1"),
    finish: async options => events.push(options),
  };
}

test("each run opens its own space and never claims the principal's window", async () => {
  const names = [];
  const events = [];
  const sdk = {
    taskSpace: async name => { names.push(name); return space(events); },
    claimTaskSpace: () => assert.fail("the principal's window is not the service's"),
    listTaskSpaces: () => assert.fail("no existing space is looked up"),
  };
  const first = await openOwnedTab(sdk);
  await first.close();
  await (await openOwnedTab(sdk)).close();
  assert.equal(first.page.label, "p1");
  assert.equal(names.length, 2);
  assert.notEqual(names[0], names[1]);
  assert.deepEqual(events, [{keep: []}, {keep: []}]);
});

test("a tab left for sign-in keeps only the service's own space open", async () => {
  const events = [];
  const owned = await openOwnedTab({taskSpace: async () => space(events)});
  await owned.close({keepPage: true});
  assert.deepEqual(events, [{keep: ["p1"]}]);
});

test("a space whose first page cannot be read is closed", async () => {
  const events = [];
  await assert.rejects(openOwnedTab({taskSpace: async () => ({
    pages: async () => { throw Error("space unavailable"); },
    finish: async options => events.push(options),
  })}), /space unavailable/);
  assert.deepEqual(events, [{keep: []}]);
});

test("the new space's first page starts blank", async () => {
  const owned = await openOwnedTab({taskSpace: async () => space([])});
  assert.equal(await owned.page.url(), "about:blank");
});

test("transient cleanup retries only the owned space and persistent errors surface", async () => {
  for (const persistent of [false, true]) {
    let calls = 0;
    const owned = await openOwnedTab({taskSpace: async () => ({
      ...space([]),
      finish: async options => {
        assert.deepEqual(options.keep, []);
        calls++;
        if (calls === 1 || persistent) throw Error("connection lost");
      },
    })});
    if (persistent) await assert.rejects(owned.close(), /connection lost/);
    else await owned.close();
    assert.equal(calls, 2);
  }
});
