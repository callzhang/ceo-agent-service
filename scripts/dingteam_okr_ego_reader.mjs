// Executed by ego-browser with a generated, non-secret config literal.
const paths = {
  periods: "/data/okr/person/period/list",
  objectives: "/data/okr/objective/showListView/v2",
  comments: "/data/okr/objective/findCommentList/v2",
  detail: "/data/okr/objective/findKrDetail",
  history: "/data/okr/objective/log/progressHistory",
};

class DingteamLoginRequired extends Error {
  code = "okr_ego_login_required";

  constructor() {
    super("Continue Dingteam OKR sign-in in the existing Ego Lite window");
  }
}

function normalizePeriod(name) {
  const quarters = {一: "1", 二: "2", 三: "3", 四: "4"};
  return String(name || "").toLowerCase().replace(/\s/g, "").replace(/[年第]/g, "")
    .replace(/([一二三四1-4])季度/g, (_, quarter) => "q" + (quarters[quarter] || quarter))
    .replace(/季/g, "");
}

function matchesTab(tab) {
  const url = new URL(tab.url || "about:blank");
  return url.origin === config.origin && url.pathname === config.pagePath &&
    Object.entries(config.tenant).every(([key, value]) => url.searchParams.get(key) === value);
}

function sameRequest(actual, expected) {
  if (actual === expected) return true;
  if (!actual || !expected || typeof actual !== "object" || typeof expected !== "object") return false;
  if (Array.isArray(actual) !== Array.isArray(expected)) return false;
  const keys = Object.keys(expected);
  return keys.length === Object.keys(actual).length && keys.every(key => sameRequest(actual[key], expected[key]));
}

async function readMember(page) {
  await page.cdp("Network.enable");
  try {
    async function read(operation, args) {
      const endpoint = config.origin + paths[operation];
      await page.events();
      const invocation = await page.evaluate(async ({operation, args, origin}) => {
        if (location.origin !== origin) throw Error("Dingteam tab left configured origin");
        const runtime = performance.getEntriesByType("resource").map(item => new URL(item.name))
          .find(url => url.origin === origin && /\/okr-runtime\.[^/]+\.js$/.test(url.pathname));
        if (!runtime) throw Error("Dingteam OKR module is not active");
        const exports = await import(runtime.href);
        const api = Object.values(exports).find(value =>
          typeof value?.person?.period?.list === "function" &&
          typeof value?.objective?.showListView?.v2 === "function" &&
          typeof value?.objective?.findCommentListV2 === "function" &&
          typeof value?.objective?.findKrDetail === "function" &&
          typeof value?.objective?.log?.progressHistory === "function");
        if (!api) throw Error("Dingteam OKR read methods are unavailable");
        const readers = {
          periods: () => api.person.period.list(args),
          objectives: () => api.objective.showListView.v2(args),
          comments: () => api.objective.findCommentListV2(args),
          detail: () => api.objective.findKrDetail(args),
          history: () => api.objective.log.progressHistory(args),
        };
        try {
          await readers[operation]();
        } catch (error) {
          // The SDK rejects with a plain object, which evaluate reports as a generic JS failure.
          if (error?.code === 103 || error?.code === "103") return {loginRequired: true};
          throw error;
        }
        return null;
      }, {operation, args, origin: config.origin}).catch(error => ({error}));
      if (invocation?.loginRequired) throw new DingteamLoginRequired();
      const responses = (await page.events()).filter(event =>
        event.method === "Network.responseReceived" && event.params.response.url === endpoint &&
        [200, 401].includes(event.params.response.status));
      for (const event of responses) {
        const requestId = event.params.requestId;
        const sent = await page.cdp("Network.getRequestPostData", {requestId});
        if (!sameRequest(JSON.parse(sent.postData), args)) continue;
        if (event.params.response.status === 401) throw new DingteamLoginRequired();
        const readback = await page.cdp("Network.getResponseBody", {requestId});
        const body = readback.base64Encoded ? Buffer.from(readback.body, "base64").toString("utf8") : readback.body;
        const receipt = JSON.parse(body);
        if (receipt.code === 103 || receipt.code === "103") throw new DingteamLoginRequired();
        if (invocation?.error) throw invocation.error;
        if (receipt.code !== 0 || !receipt.data) throw Error("Dingteam provider refused the read");
        return receipt;
      }
      if (invocation?.error) throw invocation.error;
      throw Error("Dingteam did not return a matching provider receipt");
    }

    async function pages(readPage) {
      const responses = [];
      for (let pageNumber = 1; pageNumber <= 30; pageNumber++) {
        const response = await readPage(pageNumber);
        if (response.data.pageNo !== pageNumber || !Number.isInteger(response.data.totalPages)) {
          throw Error("Dingteam page identity was not verified");
        }
        responses.push(response);
        if (pageNumber >= response.data.totalPages) return responses;
      }
      throw Error("Dingteam pagination exceeded the read limit");
    }

    const periods = await read("periods", {userId: config.userId});
    if (!Array.isArray(periods.data.list)) throw Error("Dingteam personal periods are missing");
    const matching = periods.data.list.filter(item => normalizePeriod(item.name) === config.period);
    const result = {userId: config.userId, periods};
    if (!matching.length) return result;
    if (matching.length !== 1 || !matching[0].okrId) throw Error("Dingteam requested period is ambiguous");
    result.objectives = await pages(pageNo => read("objectives", {
      mainId: matching[0].okrId, type: 0, search: {userIds: [config.userId], pageNo, pageSize: 50},
    }));
    result.evidence = [];
    for (const objective of result.objectives.flatMap(item => item.data.list)) {
      if (!objective.id || !Array.isArray(objective.krCells)) throw Error("Dingteam objective identity was not verified");
      const comments = await pages(pageNo => read("comments", {
        objectiveId: objective.id, pageNo, pageSize: 50, sort: false,
        logTypeCells: [], krId: "", commentId: "",
      }));
      const keyResults = [];
      for (const kr of objective.krCells) {
        if (!kr.id || kr.objectiveId !== objective.id) throw Error("Dingteam key result has the wrong parent");
        const detail = await read("detail", {objId: objective.id, krId: kr.id});
        const history = await read("history", {objectiveId: objective.id, krId: kr.id});
        keyResults.push({krId: kr.id, detail, history});
      }
      result.evidence.push({objectiveId: objective.id, comments, keyResults});
    }
    return result;
  } finally {
    await page.cdp("Network.disable");
  }
}

let result;
try {
  const {openOwnedTab} = await import(config.tabModule);
  const {openDingteam, keepDingteamLogin, isDingteamLogin} = await import(config.loginModule);
  const tab = await openOwnedTab({taskSpace});
  const {page} = tab;
  let keepPage = false;
  try {
    if (await openDingteam(page, config.entryUrl) === "login_required") {
      throw new DingteamLoginRequired();
    }
    if (!matchesTab({url: await page.url()})) {
      throw Error("Dingteam did not return to the configured OKR page");
    }
    result = await readMember(page);
  } catch (error) {
    if (error instanceof DingteamLoginRequired && isDingteamLogin(await page.url())) {
      keepPage = await keepDingteamLogin(tab);
    }
    throw error;
  } finally {
    await tab.close({keepPage});
  }
} catch (error) {
  result = {failure: error?.message?.slice(0, 180) || "Ego Lite read failed"};
  if (error instanceof DingteamLoginRequired) result.failureCode = error.code;
}
console.log("CEO_OKR_EGO_RESULT " + JSON.stringify(result));
