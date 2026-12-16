import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import test from "node:test";
import {runInNewContext} from "node:vm";

const origin = "https://dingokr.dingteam.com";
const periodUrl = origin + "/data/okr/person/period/list";
const program = readFileSync(new URL("../../scripts/dingteam_okr_ego_reader.mjs", import.meta.url), "utf8")
  .split("\nlet result;", 1)[0];
const readMember = runInNewContext(program + "\nreadMember;", {
  config: {origin, userId: "member", period: "2026q4"}, Buffer, URL,
});

function pageFor({evaluationResult, evaluationError, status, receipt, sent = {userId: "member"}}) {
  let eventReads = 0;
  const calls = [];
  return {
    calls,
    evaluate: async () => {
      if (evaluationError) throw evaluationError;
      return evaluationResult;
    },
    events: async () => {
      if (++eventReads === 1 || status === undefined) return [];
      return [{method: "Network.responseReceived", params: {
        requestId: "request-1", response: {url: periodUrl, status},
      }}];
    },
    cdp: async (command, params) => {
      calls.push(command);
      if (params) assert.equal(params.requestId, "request-1");
      if (command === "Network.getRequestPostData") return {postData: JSON.stringify(sent)};
      if (command === "Network.getResponseBody") return {body: JSON.stringify(receipt), base64Encoded: false};
    },
  };
}

test("a native SDK sign-in rejection reports the shared source problem", async () => {
  const page = pageFor({evaluationResult: {loginRequired: true}});
  await assert.rejects(readMember(page), {code: "okr_ego_login_required"});
  assert.equal(page.calls.at(-1), "Network.disable");
});

test("an exact provider HTTP 401 is a sign-in failure, while unrelated 401s prove nothing", async () => {
  const evaluationError = Error("JavaScript evaluation failed");
  await assert.rejects(readMember(pageFor({status: 401, evaluationError})), {code: "okr_ego_login_required"});
  await assert.rejects(readMember(pageFor({evaluationError})), evaluationError);
  await assert.rejects(readMember(pageFor({status: 401, sent: {userId: "other"}})), /matching provider receipt/);
});

test("a matching provider code 103 is not an empty quarter", async () => {
  await assert.rejects(readMember(pageFor({status: 200, receipt: {code: 103}})), {code: "okr_ego_login_required"});
  const result = await readMember(pageFor({status: 200, receipt: {code: 0, data: {list: []}}}));
  assert.equal(result.periods.code, 0);
  assert.equal(result.periods.data.list.length, 0);
});
