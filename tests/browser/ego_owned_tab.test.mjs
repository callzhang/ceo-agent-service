import assert from "node:assert/strict";
import test from "node:test";
import {openOwnedTab} from "../../scripts/ego_owned_tab.mjs";

test("an existing window with unmanaged tabs allocates and closes only the service tab", async () => {
  const events = [];
  const page = {close: async () => events.push("close service tab")};
  const task = {
    newPage: async () => page,
    adopt: () => assert.fail("user tabs would consume the service's page budget"),
    finish: async options => events.push(options),
  };
  const owned = await openOwnedTab(5, {
    listTaskSpaces: async () => [{id: 5, ownership: "user"}],
    claimTaskSpace: async () => task,
  });

  assert.equal(owned.page, page);
  await owned.close();
  assert.deepEqual(events, ["close service tab", {keep: []}]);
});

test("a failed tab allocation releases the already-open window claim", async () => {
  const calls = [];
  await assert.rejects(openOwnedTab(5, {
    listTaskSpaces: async () => [{id: 5, ownership: "user"}],
    claimTaskSpace: async () => ({
      newPage: async () => { throw Error("tab unavailable"); },
      finish: async options => calls.push(options),
    }),
  }), /tab unavailable/);
  assert.deepEqual(calls, [{keep: []}]);
});
