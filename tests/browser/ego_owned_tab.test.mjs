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
  const owned = await openOwnedTab({
    listTaskSpaces: async () => [{id: 5, ownership: "user"}],
    claimTaskSpace: async () => task,
  });

  assert.equal(owned.page, page);
  await owned.close();
  assert.deepEqual(events, ["close service tab", {keep: []}]);
});

test("a failed tab allocation releases the already-open window claim", async () => {
  const calls = [];
  await assert.rejects(openOwnedTab({
    listTaskSpaces: async () => [{id: 5, ownership: "user"}],
    claimTaskSpace: async () => ({
      newPage: async () => { throw Error("tab unavailable"); },
      finish: async options => calls.push(options),
    }),
  }), /tab unavailable/);
  assert.deepEqual(calls, [{keep: []}]);
});

test("releases the window while leaving the selected login tab open", async () => {
  const page = {label: "login", close: () => assert.fail("login must stay open")};
  const task = {
    newPage: async () => page,
    finish: async options => assert.deepEqual(options, {keep: ["login"]}),
  };
  const owned = await openOwnedTab({
    listTaskSpaces: async () => [{id: 5, ownership: "user"}],
    claimTaskSpace: async () => task,
  });
  await owned.close({keepPage: true});
});

test("uses the principal's own window whatever its id, never an agent space", async () => {
  const claimed = [];
  const owned = await openOwnedTab({
    listTaskSpaces: async () => [{id: 9, ownership: "agent"}, {id: 3, ownership: "user"}, {id: 0, ownership: "user"}],
    claimTaskSpace: async id => { claimed.push(id); return {newPage: async () => ({}), finish: async () => {}}; },
  });
  assert.ok(owned.page);
  assert.deepEqual(claimed, [0]);
});

test("with no open window of the principal there is nothing to claim", async () => {
  await assert.rejects(openOwnedTab({
    listTaskSpaces: async () => [{id: 5, ownership: "agent"}],
    claimTaskSpace: async () => assert.fail("must not claim an agent space"),
  }), /no open window/);
});
