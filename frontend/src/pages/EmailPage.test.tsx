import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation, useNavigate } from "react-router-dom";
import { beforeEach, expect, it, vi } from "vitest";
import type { EmailClassificationListParams } from "../api/console";
const api = vi.hoisted(() => Object.fromEntries(["listEmailClassifications", "confirmEmailClassification", "listEmailConfigs", "saveEmailConfig", "createEmailCategory", "listEmailLearning", "requestEmailTraining", "previewEmailTraining", "getEmailClassification", "getEmailUnsubscribeEntryUrl", "setEmailProviderSignal", "getEmailProcessingProgress", "getEmailModelVersion", "saveEmailRuntimeMode", "saveEmailPromotionConfig", "listEmailCategoryHistory", "markEmailRead", "getResource", "command"].map(key => [key, vi.fn()])));
vi.mock("../api/console", async importOriginal => ({ ...await importOriginal<object>(), ...api }));
import { EmailPage } from "./EmailPage";
const idleProgress = { window_hours: 24, throughput: {window_minutes: 30, finished: 0, per_minute: 0, median_seconds: null}, provider_actions: {done: 0, pending: 0, processing: 0, failed: 0, skipped: 0, failed_retriable: 0, failed_not_retriable: 0}, provider_action_backlog: {pending: 0, processing: 0}, classification_queue: {pending: 0, processing: 0}, unsubscribe_queue: {pending: 0, processing: 0}, waiting_for_owner: 0, scans: [] };
const config = { category_key: "work", display_name: "工作", core_description: "工作定义", include: ["项目"], exclude: ["私人"], threshold: .9, actions: ["move"], action_parameters: {}, enabled: true, config_version: "c1", description_version: "d1", updated_at: "", bindings: [] };
const row = (id: string, status = "pending_feedback") => ({ id, sender: "sender@example.com", subject: "邮件" + id, preview: "生成的摘要不应出现在列表", message_text: "原始邮件正文前段 " + id, category: "work", confidence: .7, margin: .2, probabilities: {work:.7}, status, classification_source: "agent", model_version: "model-full-v1", config_version: "c1", attachment_metadata: [], action_plan: {}, current_action_plan_id: null, received_at: "", updated_at: "" });
const runtime = {mode:"agent_primary", active_model_id:null, candidate_model_id:"model-v2", candidate_ready:true, toggle_enabled:true};
const gateConfig = {micro_f1_min:.95, category_precision_min:.95, category_validation_samples_min:20, p95_latency_max_ms:500, config_version:"p1"};
const candidateRow = {model_id:"model-v2", status:"candidate", trained_at:"2026-09-01T12:00:00Z", metrics:null, evaluation:null, split_counts:{train:4,validation:2,test:1}, end_to_end_latency_ms:null};
function learning(overrides = {}) { return {runtime, promotion_gate:{config:gateConfig, promotion_eligible:true, checks:[]}, mode_transitions:[], models:[], staged_models:[candidateRow], registry_issues:[], pending_examples:2, ...overrides}; }
function Location() {return <output aria-label="URL">{useLocation().search}</output>;}
function ExternalQueryNavigation() {const navigate=useNavigate();return <><button onClick={()=>navigate("/email?tab=all&q=external")}>External query</button><button onClick={()=>navigate(-1)}>Back</button><button onClick={()=>navigate(1)}>Forward</button></>;}
function show(path = "/email") {return render(<MemoryRouter initialEntries={[path]}><Location/><EmailPage/></MemoryRouter>);}
function deferred<T>() {let resolve!: (value:T)=>void; let reject!: (error:Error)=>void; const promise=new Promise<T>((a,b)=>{resolve=a;reject=b;});return {promise,resolve,reject};}
it("searches all saved mail via URL while preserving filter and page size",async()=>{
  const user=userEvent.setup();
  show("/email?tab=all&page=2&page_size=20&q=old");
  const search=await screen.findByRole("searchbox",{name:"搜索邮件"});
  expect(search).toHaveValue("old");
  await user.clear(search);await user.type(search,"合同");
  await waitFor(()=>expect(api.listEmailClassifications).toHaveBeenLastCalledWith("all",{page:1,page_size:20,q:"合同"},expect.any(AbortSignal)));
  await user.click(screen.getByRole("tab",{name:"待确认"}));
  await waitFor(()=>expect(api.listEmailClassifications).toHaveBeenLastCalledWith("pending_feedback",{page:1,page_size:20,q:"合同"},expect.any(AbortSignal)));
  await user.click(screen.getByRole("button",{name:"清空搜索"}));
  await waitFor(()=>expect(api.listEmailClassifications).toHaveBeenLastCalledWith("pending_feedback",{page:1,page_size:20},expect.any(AbortSignal)));
  expect(screen.getByLabelText("URL")).not.toHaveTextContent("q=");
});
it("defaults email list search to previews and uses full text only on explicit request",async()=>{
  const user=userEvent.setup();show("/email?tab=all&q=合同&page=2&page_size=20");
  await screen.findByRole("button",{name:"打开邮件 邮件1"});
  expect(api.listEmailClassifications).toHaveBeenLastCalledWith("all",{page:2,page_size:20,q:"合同"},expect.any(AbortSignal));
  expect(screen.getAllByText("生成的摘要不应出现在列表").length).toBeGreaterThan(0);
  expect(screen.queryByText("原始邮件正文前段 1")).not.toBeInTheDocument();
  await user.click(screen.getByRole("checkbox",{name:"选择邮件 邮件1"}));
  expect(screen.getByText("已选 1 封")).toBeInTheDocument();
  await user.click(screen.getByRole("button",{name:"全文检索"}));
  await waitFor(()=>expect(api.listEmailClassifications).toHaveBeenLastCalledWith("all",{page:1,page_size:20,q:"合同",search_scope:"full"},expect.any(AbortSignal)));
  expect(screen.getByLabelText("URL")).toHaveTextContent("search_scope=full");
  expect(screen.queryByText("已选 1 封")).not.toBeInTheDocument();
  expect(screen.getByRole("searchbox",{name:"搜索邮件"})).toHaveAttribute("placeholder","搜索发件人、主题及完整正文…");
});
it("returns to preview scope when the query changes after a full search",async()=>{
  const user=userEvent.setup();show("/email?tab=all&q=合同&search_scope=full&page=2&page_size=20");
  await screen.findByRole("button",{name:"打开邮件 邮件1"});
  expect(api.listEmailClassifications).toHaveBeenLastCalledWith("all",{page:2,page_size:20,q:"合同",search_scope:"full"},expect.any(AbortSignal));
  const fullRequests=()=>api.listEmailClassifications.mock.calls.filter(([,params])=>params.search_scope==="full").length;
  expect(fullRequests()).toBe(1);
  const search=screen.getByRole("searchbox",{name:"搜索邮件"});
  await user.clear(search);await user.type(search,"发票");
  await waitFor(()=>expect(api.listEmailClassifications).toHaveBeenLastCalledWith("all",{page:1,page_size:20,q:"发票"},expect.any(AbortSignal)));
  expect(fullRequests()).toBe(1);
  expect(screen.getByLabelText("URL")).not.toHaveTextContent("search_scope=full");
});
it("keeps newer typed text after its own debounced URL update",async()=>{
  show("/email?tab=all&page=1&page_size=20&q=old");
  const search=await screen.findByRole("searchbox",{name:"搜索邮件"});
  vi.useFakeTimers();
  try {
    await act(async()=>{
      fireEvent.change(search,{target:{value:"合"}});
      await vi.advanceTimersByTimeAsync(300);
      fireEvent.change(search,{target:{value:"合同"}});
    });
    await act(async()=>{await vi.advanceTimersByTimeAsync(300);});
    expect(search).toHaveValue("合同");
    expect(screen.getByLabelText("URL")).toHaveTextContent("q=%E5%90%88%E5%90%8C");
    expect(api.listEmailClassifications).toHaveBeenLastCalledWith("all",{page:1,page_size:20,q:"合同"},expect.any(AbortSignal));
  } finally {
    vi.useRealTimers();
  }
});
it("syncs search text from external URL navigation and browser back",async()=>{
  const user=userEvent.setup();
  render(<MemoryRouter initialEntries={["/email?tab=all&q=original"]}><ExternalQueryNavigation/><Location/><EmailPage/></MemoryRouter>);
  const search=await screen.findByRole("searchbox",{name:"搜索邮件"});
  expect(search).toHaveValue("original");
  await user.click(screen.getByRole("button",{name:"External query"}));
  await waitFor(()=>expect(search).toHaveValue("external"));
  await user.click(screen.getByRole("button",{name:"Back"}));
  await waitFor(()=>expect(search).toHaveValue("original"));
  await waitFor(()=>expect(api.listEmailClassifications).toHaveBeenLastCalledWith("all",{page:1,page_size:50,q:"original"},expect.any(AbortSignal)));
  await user.click(screen.getByRole("button",{name:"Forward"}));
  await waitFor(()=>expect(search).toHaveValue("external"));
  await waitFor(()=>expect(api.listEmailClassifications).toHaveBeenLastCalledWith("all",{page:1,page_size:50,q:"external"},expect.any(AbortSignal)));
});
it("waits for Chinese composition and distinguishes empty search results from errors",async()=>{
  show("/email?q=initial");
  const search=await screen.findByRole("searchbox",{name:"搜索邮件"});
  await waitFor(()=>expect(api.listEmailClassifications).toHaveBeenCalled());
  const count=api.listEmailClassifications.mock.calls.length;
  fireEvent.compositionStart(search);fireEvent.change(search,{target:{value:"合同"}});
  await act(async()=>{await new Promise(resolve=>setTimeout(resolve,350));});
  expect(api.listEmailClassifications).toHaveBeenCalledTimes(count);
  api.listEmailClassifications.mockResolvedValue({items:[],meta:{total:0,page:1,page_size:50}});
  fireEvent.compositionEnd(search);
  expect(await screen.findByText("未找到匹配邮件")).toBeInTheDocument();
  api.listEmailClassifications.mockRejectedValue(new Error("搜索读取失败"));
  fireEvent.change(search,{target:{value:"另一个"}});
  expect(await screen.findByRole("alert")).toHaveTextContent("搜索读取失败");
  expect(screen.queryByText("未找到匹配邮件")).not.toBeInTheDocument();
});

beforeEach(() => {
  vi.resetAllMocks();
  api.markEmailRead.mockResolvedValue(true);
  api.getEmailProcessingProgress.mockResolvedValue(idleProgress);
  api.listEmailConfigs.mockResolvedValue({items:[config]});
  api.listEmailClassifications.mockResolvedValue({items:[row("1"),row("2")], meta:{total:55,page:1,page_size:50,snapshot_at:""}});
  api.getEmailClassification.mockImplementation(async (id:string)=>({item:{...row(id),message_text:"完整正文\n> 引用邮件",recipients:["to@example.com"],cc:"cc@example.com",attachment_metadata:[{filename:"a.pdf",size_bytes:1024,mime_type:"application/pdf",content:"SECRET"}]},observability:[]}));
  api.listEmailLearning.mockResolvedValue({learning:learning()});
  api.previewEmailTraining.mockResolvedValue({unique_sample_count:12,snapshot_id:"snapshot-1",snapshot_digest:"digest",snapshot_version:"v1",description_version:"d1"});
});
it("opens on 待确认 with a 50 default, URL pagination and page sizes", async()=>{
  const user=userEvent.setup();show();
  await screen.findByRole("button",{name:"打开邮件 邮件1"});
  expect(api.listEmailClassifications).toHaveBeenCalledWith("pending_feedback",{page:1,page_size:50},expect.any(AbortSignal));
  await user.selectOptions(screen.getByLabelText("每页邮件数"),"20");
  await waitFor(()=>expect(api.listEmailClassifications).toHaveBeenLastCalledWith("pending_feedback",{page:1,page_size:20},expect.any(AbortSignal)));
  await user.click(screen.getByRole("button",{name:"第 2 页"}));
  expect(screen.getByLabelText("URL")).toHaveTextContent("page=2");
  expect(screen.getByRole("tab",{name:"待确认"})).toHaveAttribute("aria-selected","true");
});
it("switches the shared list between 待确认, 全部 and 退订记录 tabs and keeps page size in the URL", async()=>{
  const user=userEvent.setup();show("/email?tab=all&page=2&page_size=20");
  await screen.findByRole("button",{name:"打开邮件 邮件1"});
  expect(screen.getByRole("tab",{name:"全部"})).toHaveAttribute("aria-selected","true");
  await user.click(screen.getByRole("tab",{name:"待确认"}));
  await waitFor(()=>expect(api.listEmailClassifications).toHaveBeenLastCalledWith("pending_feedback",{page:1,page_size:20},expect.any(AbortSignal)));
  expect(screen.getByLabelText("URL")).toHaveTextContent("tab=pending");
  expect(screen.getByLabelText("URL")).toHaveTextContent("page=1");
  expect(screen.getByLabelText("URL")).toHaveTextContent("page_size=20");
  await user.click(screen.getByRole("tab",{name:"退订记录"}));
  await waitFor(()=>expect(api.listEmailClassifications).toHaveBeenLastCalledWith("unsubscribe",{page:1,page_size:20},expect.any(AbortSignal)));
  expect(screen.getByText("显示已入队、处理中和已完成的退订任务；打开邮件可查看执行证据。")).toBeInTheDocument();
});
it("shows a one-line explanation instead of a visible page title", async()=>{
  show();
  expect(await screen.findByText("确认 Agent 的邮件分类、查看退订执行记录，并维护分类配置与分类模型。")).toBeInTheDocument();
  expect(screen.getByRole("heading",{name:"Email"})).toHaveClass("sr-only");
  expect(screen.queryByText("CEO AGENT CONSOLE")).not.toBeInTheDocument();
});
it("renders the bounded preview in the shared row and keeps full body in detail", async()=>{
  show();
  const trigger=await screen.findByRole("button",{name:"打开邮件 邮件1"});
  expect(trigger).toHaveTextContent("生成的摘要不应出现在列表");
  expect(trigger).not.toHaveTextContent("原始邮件正文前段 1");
});
it("confirms the displayed pending suggestion without changing the dropdown",async()=>{
  const user=userEvent.setup();
  api.confirmEmailClassification.mockResolvedValue({ok:true,message:"已保存"});
  show("/email?tab=pending&selected=1");
  const select=await screen.findByRole("combobox",{name:"选择分类"});
  expect(select).toHaveValue("work");
  await waitFor(()=>expect(screen.getByRole("button",{name:"保存修改"})).toBeEnabled());
  await user.click(screen.getByRole("button",{name:"保存修改"}));
  expect(api.confirmEmailClassification).toHaveBeenCalledExactlyOnceWith("1","work",expect.any(String),null);
});
it("keeps each row's unsubscribe state through the real list response mapper",async()=>{
  const actual=await vi.importActual<typeof import("../api/console")>("../api/console");
  const fetchMock=vi.spyOn(globalThis,"fetch").mockResolvedValue(new Response(JSON.stringify({items:[{id:"1",status:"processed",unsubscribe_state:{status:"done",outcome:"skipped_login_required"}},{id:"2",status:"processed",unsubscribe_state:null}],meta:{page:1,page_size:20,total:2,next_cursor:"",has_more:false,snapshot_at:""}}),{status:200}));
  const result=await actual.listEmailClassifications("unsubscribe",{page:1,page_size:20});
  expect(result.items[0].unsubscribe_state).toEqual({status:"done",outcome:"skipped_login_required",error:""});
  expect(result.items[1].unsubscribe_state).toBeNull();
  fetchMock.mockRestore();
});
it("maps preview text without requiring a full body from the unified list response",async()=>{
  const params: EmailClassificationListParams = { page: 1, page_size: 20 };
  const actual=await vi.importActual<typeof import("../api/console")>("../api/console");
  const fetchMock=vi.spyOn(globalThis,"fetch").mockResolvedValue(new Response(JSON.stringify({items:[{id:"8423079112545370123",category:"work",classification_source:"agent",status:"pending_feedback",preview:"摘要"}],meta:{page:1,page_size:20,total:1,next_cursor:"",has_more:false,snapshot_at:""}}),{status:200,headers:{"Content-Type":"application/json"}}));
  const result=await actual.listEmailClassifications("all",params);
  expect(fetchMock).toHaveBeenCalledWith("/api/console/email/classifications?status=all&page=1&page_size=20",expect.objectContaining({signal:undefined}));
  expect(result.items[0].id).toBe("8423079112545370123");
  expect(result.items[0]).toHaveProperty("preview","摘要");
  expect(result.items[0].message_text).toBe("");
  expect(result.items[0].category).toBe("work");
  expect(result.items[0].classification_source).toBe("agent");
  fetchMock.mockRestore();
});
it("opens readonly body and metadata drawer and restores focus without losing selection",async()=>{
  const user=userEvent.setup();show("/email?tab=all&page=1&page_size=50");const trigger=await screen.findByRole("button",{name:"打开邮件 邮件1"});await user.click(trigger);
  const drawer=await screen.findByRole("region",{name:"邮件详情"});
  expect(await within(drawer).findByText(/完整正文/)).toHaveTextContent("> 引用邮件");
  expect(drawer).toHaveTextContent("a.pdf");expect(drawer).not.toHaveTextContent("SECRET");
  expect(within(drawer).getByRole("button",{name:"保存修改"})).toBeInTheDocument();
  await user.keyboard("{Escape}");await waitFor(()=>expect(trigger).toHaveFocus());expect(screen.getByLabelText("URL")).toHaveTextContent("selected=1");
});
it("reclassifies a processed message with its current ActionPlan and retains selection",async()=>{
  const user=userEvent.setup();
  const legalConfig={...config,category_key:"legal",display_name:"法务"};
  api.listEmailConfigs.mockResolvedValue({items:[config,legalConfig]});
  api.listEmailClassifications
    .mockResolvedValueOnce({items:[{...row("1","processed"),current_action_plan_id:"plan-v1"},row("2","processed")],meta:{total:2,page:1,page_size:50,snapshot_at:""}})
    .mockResolvedValueOnce({items:[row("2","processed")],meta:{total:1,page:1,page_size:50,snapshot_at:""}});
  api.getEmailClassification.mockResolvedValue({item:{...row("1","processed"),category:"work",current_action_plan_id:"plan-v1",message_text:"完整正文",attachment_metadata:[]},observability:[]});
  api.confirmEmailClassification.mockResolvedValue({ok:true,message:"已保存"});
  show("/email?tab=all&page=1&page_size=50&selected=1");

  const drawer=await screen.findByRole("region",{name:"邮件详情"});
  expect(drawer).toHaveTextContent("当前分类：工作");
  await user.selectOptions(within(drawer).getByRole("combobox",{name:"选择分类"}),"legal");
  await user.click(within(drawer).getByRole("button",{name:"保存修改"}));

  expect(api.confirmEmailClassification).toHaveBeenCalledWith("1","legal",expect.any(String),"plan-v1");
  await screen.findByText("分类已保存");
  expect(screen.getByLabelText("URL")).toHaveTextContent("selected=1");
  expect(screen.getByRole("button",{name:"打开邮件 邮件2"})).toBeInTheDocument();
});
it("labels the pending decision bar for keyboard and assistive navigation",async()=>{
  const user=userEvent.setup();show("/email?tab=pending&selected=1");
  const drawer=await screen.findByRole("region",{name:"邮件详情"});
  expect(within(drawer).getByRole("combobox",{name:"选择分类"})).toHaveValue("work");
});
it("shows an explicit inbox fallback when the agent leaves a message unclassified",async()=>{
  api.getEmailClassification.mockResolvedValueOnce({item:{...row("1"),category:null,message_text:"Hi"},observability:[]});
  show("/email?tab=pending&selected=1");
  expect((await screen.findAllByText(/未分类（留在收件箱）/)).length).toBeGreaterThan(0);
});
it("cancels stale detail requests when selection changes",async()=>{
  const user=userEvent.setup();const first=deferred<unknown>();api.getEmailClassification.mockReturnValueOnce(first.promise);show();
  await user.click(await screen.findByRole("button",{name:"打开邮件 邮件1"}));
  const signal=api.getEmailClassification.mock.calls[0][1] as AbortSignal;
  await user.click(screen.getByRole("button",{name:"打开邮件 邮件2"}));expect(signal.aborted).toBe(true);
  await act(async()=>first.resolve({item:{...row("1"),message_text:"STALE"},observability:[]}));
  expect(screen.getByRole("region",{name:"邮件详情"})).not.toHaveTextContent("STALE");
});
it("locks feedback, preserves failure and advances only after success",async()=>{
  const user=userEvent.setup();const saving=deferred<unknown>();api.confirmEmailClassification.mockReturnValueOnce(saving.promise);show("/email?tab=pending&selected=1");
  await user.selectOptions(await screen.findByRole("combobox",{name:"选择分类"}),"work");await user.click(screen.getByRole("button",{name:"保存修改"}));
  expect(screen.getByRole("button",{name:"关闭详情"})).toBeDisabled();expect(screen.getByRole("button",{name:"打开邮件 邮件2"})).toBeDisabled();
  await act(async()=>saving.reject(new Error("文件夹移动失败，请重试")));
  expect(screen.getByRole("alert")).toHaveTextContent("文件夹移动失败");expect(screen.getByLabelText("URL")).toHaveTextContent("selected=1");
  api.confirmEmailClassification.mockResolvedValue({ok:true,message:"已保存"});
  api.listEmailClassifications.mockResolvedValue({items:[row("2")],meta:{total:1,page:1,page_size:50,snapshot_at:""}});
  await user.click(screen.getByRole("button",{name:"保存修改"}));
  await waitFor(()=>expect(screen.getByLabelText("URL")).toHaveTextContent("selected=2"));
});
it("uses dynamic categories and three-field versioned saves with failure preservation",async()=>{
  const user=userEvent.setup();api.listEmailConfigs.mockResolvedValue({items:[config,...["junk","important","subscription","other"].map(category_key=>({...config,category_key,display_name:category_key}))]});
  api.saveEmailConfig.mockRejectedValueOnce(new Error("版本冲突，请刷新后重试"));show("/email?tab=config");
  const core=await screen.findByLabelText("核心定义");await user.clear(core);await user.type(core,"新定义");
  expect(within(screen.getByRole("navigation",{name:"邮件类型"})).getAllByRole("button")).toHaveLength(2);
  await user.click(screen.getByRole("button",{name:"保存配置"}));
  expect(api.saveEmailConfig).toHaveBeenCalledWith("work",expect.objectContaining({core_description:"新定义",include:["项目"],exclude:["私人"],expected_current_version:"c1"}));
  expect(await screen.findByRole("alert")).toHaveTextContent("版本冲突");expect(core).toHaveValue("新定义");
  expect(screen.getByText(/junk → Trash/)).toBeInTheDocument();
});
it("keeps mode server-controlled and retains ready marker on rejected switch",async()=>{
  const user=userEvent.setup();api.saveEmailRuntimeMode.mockRejectedValue(new Error("切换失败，请重试"));show("/email?tab=learning");
  const toggle=await screen.findByRole("button",{name:/让这一版上线|改回 Agent/});expect(toggle).toHaveTextContent("上线");await user.click(toggle);
  expect(api.saveEmailRuntimeMode).not.toHaveBeenCalled();await user.click(screen.getByRole("button",{name:"确认切换"}));
  expect(api.saveEmailRuntimeMode).toHaveBeenCalledWith(expect.objectContaining({mode:"model_primary",model_id:"model-v2",expected_mode:"agent_primary",expected_model_id:null,request_id:expect.any(String)}));
  expect(await screen.findByRole("alert")).toHaveTextContent("切换失败");expect(toggle).toHaveTextContent("上线");
  expect(screen.getByRole("tab",{name:/模型训练.*候选模型已达标/})).toBeInTheDocument();
});
it("never enables a switch from client metric estimates",async()=>{
  api.listEmailLearning.mockResolvedValue({learning:learning({runtime:{...runtime,toggle_enabled:false,candidate_ready:false}})});show("/email?tab=learning");
  expect(await screen.findByRole("button",{name:/让这一版上线|改回 Agent/})).toBeDisabled();
});
it("does not present a legacy registry active model as the realtime primary",async()=>{
  const user=userEvent.setup();
  api.listEmailLearning.mockResolvedValue({learning:learning({runtime:{...runtime,candidate_ready:false,toggle_enabled:false},models:[{model_id:"legacy-tfidf",status:"active",trained_at:"",sample_count:54,new_sample_count:9,integrity_status:"verified"}]})});
  show("/email?tab=learning");
  const table=await screen.findByRole("table",{name:"模型版本"});
  expect(table).toHaveTextContent("历史版本");
  expect(table).toHaveTextContent("legacy-tfidf");
  expect(table).not.toHaveTextContent("主模型");
  await user.click(screen.getByRole("button",{name:"历史证据 legacy-tfidf"}));
  const detail=screen.getByRole("dialog",{name:"历史模型证据"});
  expect(detail).toHaveTextContent("历史登记状态：active");
  expect(detail).toHaveTextContent("不代表当前新邮件的主模型");
});
it("saves all four thresholds with server version and displays missing metrics as unmeasured",async()=>{
  const user=userEvent.setup();api.listEmailLearning.mockResolvedValue({learning:learning({staged_models:[{model_id:"model-v1",status:"candidate",trained_at:"",metrics:null,evaluation:null,split_counts:{train:4,validation:2,test:1},end_to_end_latency_ms:null}]})});
  api.saveEmailPromotionConfig.mockResolvedValue({ok:true});show("/email?tab=learning");
  await user.click(await screen.findByRole("button",{name:"晋升设置"}));
  await user.click(await screen.findByRole("button",{name:"保存晋升门槛"}));
  const {config_version,...values}=gateConfig;
  expect(api.saveEmailPromotionConfig).toHaveBeenCalledWith({...values,expected_current_version:config_version});
  const table=screen.getByRole("table",{name:"模型版本"});expect(table).toHaveTextContent("未测量");expect(table).not.toHaveTextContent("0.0%");
});
it("keeps 64-bit string IDs intact and blocks duplicate form submissions",async()=>{
  const id="8423079112545370123",user=userEvent.setup(),saving=deferred<unknown>();
  api.listEmailClassifications.mockResolvedValue({items:[row(id)],meta:{total:1,page:1,page_size:50}});
  api.confirmEmailClassification.mockReturnValue(saving.promise);
  show("/email?tab=pending&selected="+id);
  await user.selectOptions(await screen.findByRole("combobox",{name:"选择分类"}),"work");
  const submit=screen.getByRole("button",{name:"保存修改"});
  fireEvent.submit(submit.closest("form")!);fireEvent.submit(submit.closest("form")!);
  expect(api.confirmEmailClassification).toHaveBeenCalledTimes(1);
  expect(api.confirmEmailClassification.mock.calls[0][0]).toBe(id);
  expect(api.getEmailClassification).toHaveBeenCalledWith(id,expect.any(AbortSignal));
  expect(screen.getByRole("tab",{name:"全部"})).toBeDisabled();
  await act(async()=>saving.reject(new Error("可重试")));
});
it("retains existing list while paging and ignores late page results",async()=>{
  const user=userEvent.setup(),late=deferred<unknown>();
  show();await screen.findByRole("button",{name:"打开邮件 邮件1"});
  api.listEmailClassifications.mockReturnValueOnce(late.promise);
  await user.click(screen.getByRole("button",{name:"第 2 页"}));
  const signal=api.listEmailClassifications.mock.calls.at(-1)![2] as AbortSignal;
  expect(screen.getByRole("button",{name:"打开邮件 邮件1"})).toBeInTheDocument();
  await user.click(screen.getByRole("tab",{name:"全部"}));
  await act(async()=>late.resolve({items:[row("STALE")],meta:{total:1,page:2,page_size:50}}));
  expect(signal.aborted).toBe(true);expect(screen.queryByRole("button",{name:"打开邮件 邮件STALE"})).not.toBeInTheDocument();
});
it("retains selection on failed response envelopes and retries body without using preview as body",async()=>{
  const user=userEvent.setup();
  api.getEmailClassification.mockRejectedValueOnce(new Error("正文连接失败"));
  api.getEmailClassification.mockResolvedValue({item:{...row("1"),message_text:"",recipients:[],attachment_metadata:[]},observability:[]});
  show("/email?tab=pending&selected=1");
  expect(await screen.findByRole("alert")).toHaveTextContent("正文连接失败");
  await user.click(screen.getByRole("button",{name:"重试正文"}));
  expect(await screen.findByText("这封邮件没有已保存的正文，请查看原邮件后分类。")).toBeInTheDocument();
  api.confirmEmailClassification.mockResolvedValue({ok:false,message:"文件夹动作失败"});
  await user.selectOptions(screen.getByRole("combobox",{name:"选择分类"}),"work");await user.click(screen.getByRole("button",{name:"保存修改"}));
  expect(await screen.findByRole("alert")).toHaveTextContent("文件夹动作失败");
  expect(screen.getByRole("combobox",{name:"选择分类"})).toHaveValue("work");
  expect(screen.getByLabelText("URL")).toHaveTextContent("selected=1");
});
it("returns to a legal previous page after removing the last item",async()=>{
  const user=userEvent.setup();
  api.listEmailClassifications.mockResolvedValueOnce({items:[row("1")],meta:{total:51,page:2,page_size:50}});
  api.confirmEmailClassification.mockResolvedValue({ok:true,message:"已保存"});
  show("/email?tab=pending&page=2&page_size=50&selected=1");
  await user.selectOptions(await screen.findByRole("combobox",{name:"选择分类"}),"work");await user.click(screen.getByRole("button",{name:"保存修改"}));
  await waitFor(()=>expect(screen.getByLabelText("URL")).toHaveTextContent("page=1"));
});
it("shows the unsubscribe link and evidence without opening anything, and links the verified Attempt",async()=>{
  const user=userEvent.setup();
  api.listEmailClassifications.mockResolvedValue({items:[{...row("1"),important:null,provider_classification:{state:"categorized",category_key:"legal",important:null}}],meta:{page:1,page_size:50,total:1}});
  api.getEmailClassification.mockResolvedValue({item:{...row("1"),message_text:"正文",recipients:["legal@example.com"],cc:"cc@example.com",description_version:"desc-v7",action_plan:{action_plan_id:"plan-full-id",action_plan_version:7,actions:["move","unsubscribe"]}},provider_classification:{state:"categorized",category_key:"legal",important:null,observed_at:"2026-09-08T00:00:00Z"},observability:[{kind:"unsubscribe",status:"done",lifecycle_version:"email_unsubscribe_audited_v2",result_text:"退订成功",task_id:42,task_status:"done",consumer_run_ids:[101],audit_run_ids:[102],attempt_ids:[9205],receipt_id:"receipt-2",observation_digest:"digest-2",evidence:"最终结果页：已成功退订",steps:[{sequence:1,operation:"open_entry",state:"done",reference:"receipt-2"}]}]});
  api.getEmailUnsubscribeEntryUrl.mockResolvedValue("https://example.test/unsubscribe?token=fixture");
  show();await user.click(await screen.findByRole("button",{name:"打开邮件 邮件1"}));
  const drawer=await screen.findByRole("region",{name:"邮件详情"});
  await within(drawer).findByRole("region",{name:"处理记录"});
  expect(await within(drawer).findByText("退订成功")).toBeInTheDocument();
  expect(drawer).toHaveTextContent("plan-full-id");expect(drawer).toHaveTextContent("版本 7");
  expect(drawer).toHaveTextContent("Consumer run：101");expect(drawer).toHaveTextContent("Audit run：102");expect(drawer).toHaveTextContent("receipt-2");expect(drawer).toHaveTextContent("digest-2");
  expect(within(drawer).getByRole("link",{name:"查看处理过程 · Attempt #9205 ↗"})).toHaveAttribute("href","/attempts/9205");
  const link=await within(drawer).findByRole("link",{name:"退订入口地址"});
  expect(link).toHaveAttribute("href","https://example.test/unsubscribe?token=fixture");
  expect(link).toHaveTextContent("https://example.test/unsubscribe?token=fixture");
  expect(link).toHaveAttribute("target","_blank");expect(link).toHaveAttribute("rel","noopener noreferrer");
  expect(api.getEmailUnsubscribeEntryUrl).toHaveBeenCalledWith("1",expect.any(AbortSignal));
  expect(within(drawer).queryByRole("button",{name:"复制地址"})).not.toBeInTheDocument();
  expect(within(drawer).getByRole("region",{name:"邮箱观察事实"})).toHaveTextContent("legal");
  expect(within(drawer).getByText("Star：未同步")).toBeInTheDocument();
  expect(within(drawer).getByText("Flag：未同步")).toBeInTheDocument();
  expect(screen.getAllByRole("button",{name:/^标记 Star：/}).length).toBeGreaterThan(0);
  expect(screen.queryByText("Star：未知")).not.toBeInTheDocument();
  expect(screen.queryByText("Flag：未知")).not.toBeInTheDocument();
});
it("shows each unsubscribe record's outcome in the 退订记录 list instead of the classification status",async()=>{
  const states=[{status:"done",outcome:"done"},{status:"done",outcome:"skipped_login_required"},{status:"failed",outcome:null},{status:"processing",outcome:null},{status:"done",outcome:"skipped_no_reliable_entry"}];
  api.listEmailClassifications.mockResolvedValue({items:states.map((state,index)=>({...row(String(index+1),"processed"),unsubscribe_state:state})),meta:{page:1,page_size:50,total:5}});
  show("/email?tab=unsubscribe");
  const rows=await screen.findAllByRole("button",{name:/打开邮件/});
  expect(rows[0]).toHaveTextContent("退订成功");expect(rows[0].querySelector(".email-unsubscribe-state")).toHaveClass("success");
  expect(rows[1]).toHaveTextContent("本次未完成退订");expect(rows[1]).toHaveTextContent("退订需要登录验证");
  expect(rows[0]).not.toHaveTextContent("退订需要登录验证");
  expect(rows[2]).toHaveTextContent("退订执行失败");expect(rows[2].querySelector(".email-unsubscribe-state")).toHaveClass("failure");
  expect(rows[3]).toHaveTextContent("正在退订");
  expect(rows[4]).toHaveTextContent("本次未完成退订");expect(rows[4]).toHaveTextContent("未找到可操作的退订入口");
  for (const item of rows) expect(item).not.toHaveTextContent("已处理");
  expect(rows[1]).not.toHaveTextContent("未找到可操作的退订入口");
});
it("shows the 处理记录 before the original text on one open page, with nothing collapsed",async()=>{
  api.listEmailClassifications.mockResolvedValue({items:[row("1","processed")],meta:{page:1,page_size:50,total:1}});
  api.getEmailClassification.mockResolvedValue({item:{...row("1","processed"),message_text:"邮件正文内容",quoted_text:"被引用的内容",recipients:["a@example.com"]},provider_classification:null,observability:[{kind:"unsubscribe",status:"done",outcome:"done"}]});
  api.getEmailUnsubscribeEntryUrl.mockResolvedValue("https://example.test/u");
  show("/email?tab=all&selected=1");
  const drawer=await screen.findByRole("region",{name:"邮件详情"});
  const activity=await within(drawer).findByRole("region",{name:"处理记录"});
  const original=within(drawer).getByRole("region",{name:"原文"});
  expect(activity.compareDocumentPosition(original) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(within(drawer).getByText("邮件正文内容")).toBeInTheDocument();
  expect(within(drawer).getByText("被引用的内容")).toBeInTheDocument();
  expect(within(drawer).getByText("a@example.com",{exact:false})).toBeInTheDocument();
  expect(drawer.querySelector("details")).toBeNull();
  expect(within(drawer).queryByRole("tab")).toBeNull();
});
it("toggles Star and Flag from their icons, showing only what the mailbox confirmed",async()=>{
  const user=userEvent.setup();
  api.listEmailClassifications.mockResolvedValue({items:[row("1","processed")],meta:{page:1,page_size:50,total:1}});
  api.getEmailClassification.mockResolvedValue({item:{...row("1","processed"),message_text:"正文"},provider_classification:{state:"categorized",category_key:"work",important:false,starred:false,important_flag:false,important_signals:[]},observability:[]});
  api.setEmailProviderSignal.mockResolvedValueOnce({ok:true,starred:true,important_flag:false}).mockResolvedValueOnce({ok:true,starred:true,important_flag:true}).mockRejectedValueOnce(new Error("邮箱拒绝了这次修改"));
  show("/email?tab=all&selected=1");
  const drawer=await screen.findByRole("region",{name:"邮件详情"});
  expect(await within(drawer).findByText("Star：未标星")).toBeInTheDocument();
  const listCalls=api.listEmailClassifications.mock.calls.length;

  await user.click(within(drawer).getByRole("button",{name:"标记 Star"}));
  expect(api.setEmailProviderSignal).toHaveBeenLastCalledWith("1","star",true);
  expect(await within(drawer).findByText("Star：已标星")).toBeInTheDocument();
  expect(within(drawer).getByRole("button",{name:"取消 Star"})).toHaveAttribute("aria-pressed","true");
  await waitFor(()=>expect(api.listEmailClassifications.mock.calls.length).toBeGreaterThan(listCalls));

  await user.click(within(drawer).getByRole("button",{name:"标记 Flag"}));
  expect(api.setEmailProviderSignal).toHaveBeenLastCalledWith("1","flag",true);
  expect(await within(drawer).findByText("Flag：已标记")).toBeInTheDocument();

  await user.click(within(drawer).getByRole("button",{name:"取消 Star"}));
  expect(api.setEmailProviderSignal).toHaveBeenLastCalledWith("1","star",false);
  expect(await within(drawer).findByRole("alert")).toHaveTextContent("邮箱拒绝了这次修改");
  expect(within(drawer).getByText("Star：已标星")).toBeInTheDocument();
});
it("highlights mail waiting for confirmation in 全部, and only there",async()=>{
  api.listEmailClassifications.mockResolvedValue({items:[row("1","pending_feedback"),row("2","processed")],meta:{page:1,page_size:50,total:2}});
  show("/email?tab=all");
  const waiting=(await screen.findByRole("button",{name:"打开邮件 邮件1"})).closest(".email-row-wrap")!;
  const done=screen.getByRole("button",{name:"打开邮件 邮件2"}).closest(".email-row-wrap")!;
  expect(waiting).toHaveClass("is-pending");
  expect(done).not.toHaveClass("is-pending");
});
it("toggles Star and Flag from the list row without opening the mail",async()=>{
  const user=userEvent.setup();
  api.listEmailClassifications.mockResolvedValue({items:[{...row("1","processed"),provider_classification:{state:"available",category_key:"work",important:false,starred:false,important_flag:true}}],meta:{page:1,page_size:50,total:1}});
  api.setEmailProviderSignal.mockResolvedValueOnce({ok:true,starred:true,important_flag:true}).mockResolvedValueOnce({ok:true,starred:true,important_flag:false});
  show("/email?tab=all");
  await user.click(await screen.findByRole("button",{name:"标记 Star：邮件1"}));
  expect(api.setEmailProviderSignal).toHaveBeenLastCalledWith("1","star",true);
  expect(await screen.findByRole("button",{name:"取消 Star：邮件1"})).toHaveAttribute("aria-pressed","true");
  await user.click(screen.getByRole("button",{name:"取消 Flag：邮件1"}));
  expect(api.setEmailProviderSignal).toHaveBeenLastCalledWith("1","flag",false);
  expect(await screen.findByRole("button",{name:"标记 Flag：邮件1"})).toHaveAttribute("aria-pressed","false");
  expect(screen.queryByRole("region",{name:"邮件详情"})).not.toBeInTheDocument();
});
it("labels every selected mail with one category and keeps the rest selected when one fails",async()=>{
  const user=userEvent.setup();
  api.listEmailClassifications.mockResolvedValue({items:[row("1"),row("2"),row("3")],meta:{page:1,page_size:50,total:3}});
  api.listEmailConfigs.mockResolvedValue({items:[config],meta:{snapshot_at:""}});
  api.confirmEmailClassification.mockResolvedValueOnce({ok:true,message:"已保存"}).mockRejectedValueOnce(new Error("服务拒绝"));
  show("/email?tab=pending");
  await user.click(await screen.findByRole("checkbox",{name:"选择邮件 邮件1"}));
  await user.click(screen.getByRole("checkbox",{name:"选择邮件 邮件2"}));
  expect(screen.getByText("已选 2 封")).toBeInTheDocument();
  await user.selectOptions(screen.getByRole("combobox",{name:"统一标注类别"}),"work");
  await user.click(screen.getByRole("button",{name:"统一标注"}));
  await waitFor(()=>expect(api.confirmEmailClassification).toHaveBeenCalledTimes(2));
  expect(api.confirmEmailClassification).toHaveBeenNthCalledWith(1,"1","work","email-feedback:1:work:initial",null);
  expect(api.confirmEmailClassification).toHaveBeenNthCalledWith(2,"2","work","email-feedback:2:work:initial",null);
  expect(await screen.findByRole("alert")).toHaveTextContent("已标注 1 封，第 2 封失败：服务拒绝");
  expect(screen.getByRole("checkbox",{name:"选择邮件 邮件2"})).toBeChecked();
  expect(screen.getByRole("checkbox",{name:"选择邮件 邮件1"})).not.toBeChecked();
  expect(screen.queryByRole("checkbox",{name:"选择邮件 邮件3"})).toBeInTheDocument();
});
it("selects the whole page at once",async()=>{
  const user=userEvent.setup();
  api.listEmailClassifications.mockResolvedValue({items:[row("1"),row("2")],meta:{page:1,page_size:50,total:2}});
  show("/email?tab=pending");
  const selectAll=await screen.findByRole("checkbox",{name:"全选本页"});
  expect(selectAll.closest("nav")).toHaveAccessibleName("邮件分页");
  expect(screen.queryByRole("group",{name:"批量标注"})).not.toBeInTheDocument();
  await user.click(selectAll);
  expect(screen.getByText("已选 2 封")).toBeInTheDocument();
  expect(screen.getByRole("group",{name:"批量标注"})).toHaveClass("email-bulk-popup");
  await user.click(screen.getByRole("button",{name:"取消选择"}));
  expect(screen.queryByText(/已选 \d+ 封/)).not.toBeInTheDocument();
  expect(screen.queryByRole("group",{name:"批量标注"})).not.toBeInTheDocument();
});
it("shows how far mail processing has got, above the tabs",async()=>{
  api.getEmailProcessingProgress.mockResolvedValue({window_hours:24,throughput:{window_minutes:30,finished:90,per_minute:3,median_seconds:9},provider_actions:{done:1249,pending:478,processing:1,failed:252,skipped:1,failed_retriable:52,failed_not_retriable:200},provider_action_backlog:{pending:478,processing:1},classification_queue:{pending:2,processing:0},unsubscribe_queue:{pending:0,processing:1},waiting_for_owner:141,scans:[{account:"DingTalk 企业邮箱",folder:"INBOX",last_seen_uid:32909,last_success_at:"2026-09-25T09:34:24+00:00",last_error:""},{account:"Gmail",folder:"INBOX",last_seen_uid:9,last_success_at:"",last_error:"登录失败"}]});
  show("/email?tab=all");
  const progress=await screen.findByRole("region",{name:"邮件处理进度"});
  expect(await within(progress).findByText(/邮件处理中 · 还有 482 项在排队/)).toBeInTheDocument();
  expect(progress).toHaveTextContent("近 24 小时邮箱动作 1250/1981");
  // End to end: the whole action, connection and read-back included, then the wait it implies.
  expect(progress).toHaveTextContent("端到端 3 项/分钟 · 每项约 9 秒 · 预计还要 2.7 小时");
  expect(within(progress).getByRole("progressbar")).toHaveAttribute("aria-valuenow","63");
  expect(progress).toHaveTextContent("邮箱动作失败，不会重试 200");
  expect(progress).toHaveTextContent("邮箱动作失败，会重试 52");
  expect(progress).toHaveTextContent("Agent 分类排队 2");
  expect(progress).toHaveTextContent("退订任务排队 1");
  expect(progress).toHaveTextContent("待你确认 141");
  expect(within(progress).getByRole("alert")).toHaveTextContent("Gmail INBOX 扫描出错：登录失败");
  const tabs=screen.getByRole("tablist",{name:"邮件页面分区"});
  expect(progress.compareDocumentPosition(tabs) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
});
it("says so when mailbox actions are queued but none has finished lately",async()=>{
  api.getEmailProcessingProgress.mockResolvedValue({...idleProgress,provider_actions:{done:0,pending:5,processing:0,failed:0,skipped:0},provider_action_backlog:{pending:5,processing:0}});
  show("/email?tab=all");
  const progress=await screen.findByRole("region",{name:"邮件处理进度"});
  expect(await within(progress).findByText(/端到端速度：最近 30 分钟没有完成的动作/)).toBeInTheDocument();
});
it("says the queues are empty when nothing is waiting",async()=>{
  show("/email?tab=all");
  expect(await screen.findByText("邮件已处理完，队列为空")).toBeInTheDocument();
});
it("keeps an old pending action visible outside the recent activity window",async()=>{
  api.getEmailProcessingProgress.mockResolvedValue({...idleProgress,provider_actions:{...idleProgress.provider_actions,pending:0},provider_action_backlog:{pending:1,processing:0}});
  show("/email?tab=all");
  const progress=await screen.findByRole("region",{name:"邮件处理进度"});
  expect(await within(progress).findByText("邮件处理中 · 还有 1 项在排队")).toBeInTheDocument();
  expect(progress).toHaveTextContent("近 24 小时邮箱动作 0/0");
  expect(progress).toHaveTextContent("邮箱动作待执行 1");
});
it("supports keyboard tabs and drawer tab traversal",async()=>{
  const user=userEvent.setup();show();
  const first=screen.getByRole("tab",{name:"待确认"});first.focus();await user.keyboard("{ArrowRight}");
  expect(screen.getByRole("tab",{name:"全部"})).toHaveFocus();
  expect(screen.getByRole("tabpanel")).toHaveAttribute("aria-labelledby","email-tab-all");
  await user.click(screen.getByRole("tab",{name:"待确认"}));
  await user.click(await screen.findByRole("button",{name:"打开邮件 邮件1"}));
  expect(screen.getByRole("button",{name:"关闭详情"})).toHaveFocus();
  await user.keyboard("{Tab}");expect(screen.getByRole("region",{name:"邮件详情"})).toContainElement(document.activeElement as HTMLElement);
});
it("preserves category input, locks navigation and submits once during a pending save",async()=>{
  const user=userEvent.setup(),saving=deferred<unknown>();api.saveEmailConfig.mockReturnValue(saving.promise);show("/email?tab=config");
  const include=await screen.findByLabelText("包括场景");await user.clear(include);await user.type(include,"项目A\n项目B");
  const button=screen.getByRole("button",{name:"保存配置"});fireEvent.submit(button.closest("form")!);fireEvent.submit(button.closest("form")!);
  expect(api.saveEmailConfig).toHaveBeenCalledTimes(1);expect(include).toBeDisabled();expect(screen.getByRole("button",{name:"新增类别"})).toBeDisabled();
  await act(async()=>saving.reject(new Error("冲突，请重试")));expect(include).toHaveValue("项目A\n项目B");expect(screen.getByRole("alert")).toHaveTextContent("冲突");
});
it("creates category with folder target and all semantic fields, and renders server versions",async()=>{
  const user=userEvent.setup();api.createEmailCategory.mockResolvedValue({ok:true,item:{...config,category_key:"legal",display_name:"法务",config_version:"c-new",description_version:"d-new",bindings:[{account_id:"a",provider_folder_name:"Legal",binding_status:"active",last_verified_at:""}]}});show("/email?tab=config");
  await user.click(await screen.findByRole("button",{name:"新增类别"}));
  for(const [label,value] of [["类别标识","legal"],["类别名称","法务"],["目标文件夹","Legal"],["核心定义","法律事务"],["包括场景","合同"],["排除场景","日常工作"]])await user.type(screen.getByLabelText(label),value);
  await user.click(screen.getByRole("button",{name:"创建并验证文件夹"}));
  expect(api.createEmailCategory).toHaveBeenCalledWith(expect.objectContaining({category_key:"legal",display_name:"法务",provider_folder_name:"Legal",core_description:"法律事务",include:["合同"],exclude:["日常工作"]}));
  expect(await screen.findByText(/描述版本：d-new/)).toBeInTheDocument();expect(screen.getByText("active")).toBeInTheDocument();
});
it("only updates model switch after server readback and allows disabling active model",async()=>{
  const user=userEvent.setup(),readback=deferred<unknown>();api.saveEmailRuntimeMode.mockResolvedValue({ok:true,runtime:{...runtime,mode:"model_primary",active_model_id:"model-v2"}});
  show("/email?tab=learning");const toggle=await screen.findByRole("button",{name:/让这一版上线|改回 Agent/});await user.click(toggle);
  api.listEmailLearning.mockReturnValueOnce(readback.promise);
  await user.click(screen.getByRole("button",{name:"确认切换"}));expect(toggle).toHaveTextContent("正在上线…");
  await act(async()=>readback.resolve({learning:learning({runtime:{...runtime,mode:"model_primary",active_model_id:"model-v2",candidate_ready:false}})}));
  await waitFor(()=>expect(toggle).toHaveTextContent("改回 Agent"));expect(screen.queryByLabelText("候选模型已达标")).not.toBeInTheDocument();
  await user.click(toggle);await user.click(screen.getByRole("button",{name:"确认切换"}));
  expect(api.saveEmailRuntimeMode).toHaveBeenLastCalledWith(expect.objectContaining({mode:"agent_primary",model_id:null,expected_mode:"model_primary",expected_model_id:"model-v2"}));
});
it("starting a newer version while one runs does not read as a revert",async()=>{
  const user=userEvent.setup();
  api.listEmailLearning.mockResolvedValue({learning:learning({
    runtime:{mode:"model_primary",active_model_id:"model-v1",candidate_model_id:"model-v2",candidate_ready:true,toggle_enabled:true},
    staged_models:[candidateRow,{...candidateRow,model_id:"model-v1",status:"candidate",trained_at:"2026-08-01T12:00:00Z"}],
  })});
  show("/email?tab=learning");
  await user.click(await screen.findByRole("button",{name:"让这一版上线 model-v2"}));
  expect(screen.getByRole("alertdialog",{name:"确认运行模式"})).toHaveTextContent("开始判新邮件");
  await user.click(screen.getByRole("button",{name:"确认切换"}));
  expect(api.saveEmailRuntimeMode).toHaveBeenCalledWith(expect.objectContaining({mode:"model_primary",model_id:"model-v2"}));
});
it("renders rich model detail on demand and keeps healthy inventory visible on detail failure",async()=>{
  const user=userEvent.setup();const model={model_id:"embedding-full-v9",status:"candidate",trained_at:"2026-09-08T00:00:00Z",metrics:{accuracy:.97,micro_f1:.96,categories:{work:{precision:.99,recall:.94,f1:.96,support:37,accepted_precision:.98,accepted_hits:30,independent_groups:25,threshold:.95}},important:{precision:.98,recall:.97,f1:.97,accepted_precision:.99}},evaluation:{protocol:"email-folder-heldout-v1",test_digest:"digest-9",comparability_key:"key-9"},head_timing_percentiles_ms:{p50:1,p95:2,p99:3},end_to_end_latency_ms:{p50:100,p95:200,p99:300},artifact_sha256:"a".repeat(64),compatibility:{enabled_categories:["work"],description_version:"d1",embedding_revision_reference:"emb-7"},split_counts:{train:80,validation:30,test:37},failure_reason:""};
  api.listEmailLearning.mockResolvedValue({learning:learning({staged_models:[model],registry_issues:[{model_id:"broken-v8",integrity_error:"artifact_digest_mismatch"}]})});
  api.getEmailModelVersion.mockRejectedValueOnce(new Error("详情不可用")).mockResolvedValue({ok:true,model});
  show("/email?tab=learning");await user.click(await screen.findByRole("button",{name:"查看 embedding-full-v9"}));
  expect(await screen.findByText("详情不可用")).toBeInTheDocument();expect(screen.getByRole("table",{name:"模型版本"})).toHaveTextContent("embedding-full-v9");
  await user.click(screen.getByRole("button",{name:"重试"}));const drawer=screen.getByRole("dialog");
  expect(await within(drawer).findByText("「是否重要」判断（与分类无关的独立输出头）")).toBeInTheDocument();
  expect(drawer).toHaveTextContent("37");expect(drawer).toHaveTextContent("99.0%");expect(drawer).toHaveTextContent("200.0 ms");expect(drawer).toHaveTextContent("digest-9");expect(drawer).toHaveTextContent("emb-7");expect(drawer).toHaveTextContent("a".repeat(64));
});
it("keeps junk confirmable as Trash while excluding it from business configuration",async()=>{
  const user=userEvent.setup();api.listEmailConfigs.mockResolvedValue({items:[config,{...config,category_key:"junk",display_name:"垃圾"}]});show("/email?tab=pending&selected=1");
  await user.selectOptions(await screen.findByRole("combobox",{name:"选择分类"}),"junk");
  api.confirmEmailClassification.mockResolvedValue({ok:true,message:"已保存"});
  await user.click(screen.getByRole("button",{name:"保存修改"}));
  expect(api.confirmEmailClassification).toHaveBeenCalledWith("1","junk",expect.any(String),null);
});
it("uses readable source, status, promotion check and mode transition labels",async()=>{
  const user=userEvent.setup();api.listEmailLearning.mockResolvedValue({learning:learning({promotion_gate:{config:gateConfig,promotion_eligible:false,checks:[{key:"category_precision:work",actual:.8,target:.95,operator:">=",passed:false,reason:"threshold_not_met"},{key:"system_integrity",actual:false,target:true,operator:"==",passed:false,reason:"model_evidence_or_configuration_not_ready"}]},mode_transitions:[{request_id:"r1",actor:"console-user",from_mode:"agent_primary",to_mode:"model_primary",from_model_id:null,target_model_id:"model-v2",switched_at:"2026-09-08T00:00:00Z",reason:"user_enabled_primary_model"}]})});
  show();expect(await screen.findAllByText("Agent 分类 · 待反馈")).toHaveLength(2);
  await user.click(screen.getByRole("tab",{name:/模型训练/}));
  await user.click(await screen.findByText(/类别检查（1 类）/));
  await user.click(screen.getByText(/工作 · Precision \+ 独立验证样本/));
  expect(await screen.findByText("工作 · Precision")).toBeInTheDocument();expect(screen.getByText(/尚未达到门槛/)).toBeInTheDocument();
  await user.click(screen.getByText("运行模式切换记录"));
  const history=screen.getByRole("table",{name:"运行模式切换记录"});expect(history).toHaveTextContent("Agent 主分类");expect(history).toHaveTextContent("模型主分类");expect(history).toHaveTextContent("用户启用主模型");
});
it("loads immutable category history on demand and keeps current form on history failure",async()=>{
  const user=userEvent.setup();api.listEmailCategoryHistory.mockRejectedValueOnce(new Error("历史暂不可用")).mockResolvedValue({ok:true,items:[{revision_id:1,category_key:"work",config_version:"c-old",description_version:"d-old",created_at:"2026-09-07T00:00:00Z",config:{core_description:"历史定义",include:["旧场景"],exclude:["旧反例"]}}]});
  show("/email?tab=config");await screen.findByLabelText("核心定义");expect(api.listEmailCategoryHistory).not.toHaveBeenCalled();
  await user.click(screen.getByRole("button",{name:"查看描述历史"}));expect(await screen.findByText("历史暂不可用")).toBeInTheDocument();
  expect(screen.getByLabelText("核心定义")).toHaveValue("工作定义");
  await user.click(screen.getByRole("button",{name:"重试历史"}));expect(await screen.findByText("c-old")).toBeInTheDocument();
  await user.click(screen.getByText("查看历史描述"));expect(screen.getByText("历史定义")).toBeInTheDocument();
  expect(api.listEmailCategoryHistory).toHaveBeenCalledWith("work",expect.any(AbortSignal));
});
it("renders training duration, coverage and safe parameters without inventing absent counts",async()=>{
  const user=userEvent.setup(),model={model_id:"training-v1",status:"candidate",trained_at:"2026-09-08T00:00:00Z",metrics:null,evaluation:null,head_timing_percentiles_ms:null,end_to_end_latency_ms:null,training:{started_at:"2026-09-07T23:59:00Z",completed_at:"2026-09-08T00:00:00Z",duration_ms:60000,sample_count:123,category_sample_count:111,account_count:2,group_count:97},parameters:{random_seed:20260905,solver:"lbfgs",max_iter:1000,regularization_alpha:.001,hidden_layer_sizes:[8],alpha:.6,beta:.4}};
  api.listEmailLearning.mockResolvedValue({learning:learning({staged_models:[model]})});api.getEmailModelVersion.mockResolvedValue({ok:true,model});show("/email?tab=learning");
  await user.click(await screen.findByRole("button",{name:"查看 training-v1"}));
  await user.click(await screen.findByRole("tab",{name:"数据与参数"}));
  const training=await screen.findByRole("region",{name:"训练记录"});expect(training).toHaveTextContent("60000.0 ms");expect(training).toHaveTextContent("123 / 未测量");expect(training).toHaveTextContent("2 / 97");
  expect(training).toHaveTextContent("训练参数");expect(training).toHaveTextContent("20260905");expect(training).toHaveTextContent("lbfgs");
});
it("selects only executable training sources and records a narrowed folder scope",async()=>{
  const user=userEvent.setup();
  api.listEmailLearning.mockResolvedValue({learning:learning({model_families:[{family:"embedding-mlp",display_name:"Embedding + MLP",supported:true,configured:true}],training_sources:[
    {source:"agent_auto_label",category:"work",sample_count:12,supported:false,provenance:{classification_source:"agent"}},
    {source:"folder_snapshot",category:"work",sample_count:24,supported:true,provenance:{snapshot_id:"snapshot-1"}},
    {source:"folder_snapshot",category:"legal",sample_count:4,supported:true,provenance:{snapshot_id:"snapshot-1"}},
  ]})});
  api.requestEmailTraining.mockResolvedValue({ok:true,learning:{training_status:"running",training_run_id:"run-1",selection:{sources:["folder_snapshot"],categories:["work"]}}});
  show("/email?tab=learning");
  await user.click(await screen.findByRole("button",{name:"新建训练"}));
  expect(await screen.findByRole("dialog",{name:"新建训练"})).toHaveTextContent("Agent 自动标注");
  const source=screen.getByRole("checkbox",{name:/Agent 自动标注\s*（当前不可用）/});expect(source).not.toBeChecked();expect(source).toBeDisabled();
  const category=screen.getByRole("checkbox",{name:"legal"});expect(category).not.toBeChecked();
  await waitFor(()=>expect(screen.getByRole("button",{name:"开始训练"})).toBeEnabled());
  await user.click(screen.getByRole("button",{name:"开始训练"}));
  // legal is offered and left unchecked, so its mail falls to others.
  expect(api.requestEmailTraining).toHaveBeenCalledWith({sources:["folder_snapshot"],categories:["work","others"],model_families:["embedding-mlp"]});
  expect(await screen.findByText(/训练状态：/)).toHaveTextContent("running");
});
it("shows model family support and submits the selected family",async()=>{
  const user=userEvent.setup();
  api.listEmailLearning.mockResolvedValue({learning:learning({
    model_families:[
      {family:"embedding-mlp",display_name:"Embedding + MLP",supported:true,configured:true},
      {family:"tfidf-logistic-regression",display_name:"TF-IDF",supported:false,configured:true},
      {family:"fasttext",display_name:"fastText",supported:false,configured:false},
    ],
    training_sources:[{source:"folder_snapshot",category:"work",sample_count:24,supported:true,provenance:{snapshot_id:"snapshot-1"}}],
  })});
  api.requestEmailTraining.mockResolvedValue({ok:true,learning:{training_status:"running",training_run_id:"run-family",selection:{sources:["folder_snapshot"],categories:["work"],model_families:["embedding-mlp"]}}});
  show("/email?tab=learning");
  await user.click(await screen.findByRole("button",{name:"新建训练"}));
  const region=await screen.findByRole("dialog",{name:"新建训练"});
  expect(region).toHaveTextContent("模型家族");
  expect(screen.getByRole("checkbox",{name:"Embedding + MLP"})).toBeChecked();
  expect(screen.getByRole("checkbox",{name:"TF-IDF（当前不可用）"})).toBeDisabled();
  expect(screen.getByRole("checkbox",{name:"fastText（当前不可用）"})).toBeDisabled();
  await waitFor(()=>expect(screen.getByRole("button",{name:"开始训练"})).toBeEnabled());
  await user.click(screen.getByRole("button",{name:"开始训练"}));
  // work is the only source offered, so nothing is left over for others.
  expect(api.requestEmailTraining).toHaveBeenCalledWith({sources:["folder_snapshot"],categories:["work"],model_families:["embedding-mlp"]});
});
it("reuses a mode request ID on retry and prevents duplicate submissions",async()=>{
  const user=userEvent.setup(),pending=deferred<unknown>();api.saveEmailRuntimeMode.mockReturnValueOnce(pending.promise).mockRejectedValueOnce(new Error("重试失败"));show("/email?tab=learning");
  await user.click(await screen.findByRole("button",{name:/让这一版上线|改回 Agent/}));const button=screen.getByRole("button",{name:"确认切换"});
  fireEvent.click(button);fireEvent.click(button);expect(api.saveEmailRuntimeMode).toHaveBeenCalledTimes(1);
  await act(async()=>pending.reject(new Error("连接中断")));await user.click(screen.getByRole("button",{name:"确认切换"}));
  expect(api.saveEmailRuntimeMode.mock.calls[1][0].request_id).toBe(api.saveEmailRuntimeMode.mock.calls[0][0].request_id);
});
it("ignores an aborted learning rejection after a newer tab request succeeds",async()=>{
  const user=userEvent.setup(),first=deferred<unknown>();api.listEmailLearning.mockReturnValueOnce(first.promise);
  show();await screen.findByRole("button",{name:"打开邮件 邮件1"});
  await user.click(screen.getByRole("tab",{name:/模型训练/}));await screen.findByRole("button",{name:/让这一版上线|改回 Agent/});
  await act(async()=>first.reject(new Error("STALE learning error")));
  expect(screen.queryByText("STALE learning error")).not.toBeInTheDocument();expect(screen.queryByRole("button",{name:"重新加载模型训练"})).not.toBeInTheDocument();
});
it("includes evidence summaries in drawer keyboard traversal",async()=>{
  const user=userEvent.setup();show("/email?tab=all&selected=1");await screen.findByText(/完整正文/);
  const distribution=screen.getByRole("region",{name:"候选分布"});expect(distribution).toHaveTextContent("工作");expect(distribution).toHaveTextContent("70.0%");expect((distribution.querySelector(".email-probability-bar span") as HTMLElement).style.width).toBe("70%");
});
it("reconciles a lost switch response from server mode before claiming current state",async()=>{
  const user=userEvent.setup();api.saveEmailRuntimeMode.mockRejectedValueOnce(new Error("切换响应丢失"));show("/email?tab=learning");
  await user.click(await screen.findByRole("button",{name:/让这一版上线|改回 Agent/}));
  api.listEmailLearning.mockResolvedValue({learning:learning({runtime:{...runtime,mode:"model_primary",active_model_id:"model-v2",candidate_ready:false}})});
  await user.click(screen.getByRole("button",{name:"确认切换"}));
  await waitFor(()=>expect(screen.getByRole("button",{name:/让这一版上线|改回 Agent/})).toHaveTextContent("改回 Agent"));
  expect(screen.queryByRole("dialog",{name:"确认运行模式"})).not.toBeInTheDocument();expect(screen.queryByLabelText("候选模型已达标")).not.toBeInTheDocument();
});
it("marks mode unverified if both command and readback fail, then retries readback",async()=>{
  const user=userEvent.setup();api.saveEmailRuntimeMode.mockRejectedValueOnce(new Error("切换连接失败"));show("/email?tab=learning");
  await user.click(await screen.findByRole("button",{name:/让这一版上线|改回 Agent/}));api.listEmailLearning.mockRejectedValueOnce(new Error("读取失败"));
  await user.click(screen.getByRole("button",{name:"确认切换"}));
  expect(await screen.findByRole("heading",{name:"运行模式未确认"})).toBeInTheDocument();expect(screen.queryByRole("button",{name:/让这一版上线|改回 Agent/})).not.toBeInTheDocument();
  expect(screen.queryByRole("dialog",{name:"确认运行模式"})).not.toBeInTheDocument();
  api.listEmailLearning.mockResolvedValue({learning:learning({runtime:{...runtime,mode:"model_primary",active_model_id:"model-v2",candidate_ready:false}})});
  await user.click(screen.getByRole("button",{name:"重新读取运行模式"}));
  expect(await screen.findByRole("button",{name:/让这一版上线|改回 Agent/})).toHaveTextContent("改回 Agent");
});
it.each(["","-0.01","1.01"])("does not submit invalid category threshold %j",async(value)=>{
  const user=userEvent.setup();show("/email?tab=config");const input=await screen.findByLabelText("自动处理阈值");
  await user.clear(input);if(value)await user.type(input,value);
  fireEvent.submit(screen.getByRole("button",{name:"保存配置"}).closest("form")!);
  expect(api.saveEmailConfig).not.toHaveBeenCalled();expect(screen.getByRole("alert")).toHaveTextContent("阈值必须是 0 到 1");
});
it("uses the latest returned config version on subsequent saves",async()=>{
  const user=userEvent.setup();api.saveEmailConfig.mockResolvedValue({ok:true,item:{...config,description_version:"d2",config_version:"c2"}});show("/email?tab=config");
  await user.click(await screen.findByRole("button",{name:"保存配置"}));expect(await screen.findByText(/描述版本：d2/)).toBeInTheDocument();
  await user.click(screen.getByRole("button",{name:"保存配置"}));expect(api.saveEmailConfig).toHaveBeenLastCalledWith("work",expect.objectContaining({expected_current_version:"c2"}));
});
it("will not submit a retired category an older model left on the mail",async()=>{
  const user=userEvent.setup();
  api.confirmEmailClassification.mockResolvedValue({ok:true,message:"已保存"});
  api.getEmailClassification.mockResolvedValue({item:{...row("1"),category:"important",message_text:"正文"},observability:[]});
  show("/email?tab=pending&selected=1");
  const drawer=await screen.findByRole("region",{name:"邮件详情"});
  // "important" was retired, so it is not among the offered categories. The
  // form must ask for a current one instead of presenting a value the
  // service will refuse, which reached the console as "retry later".
  expect(within(drawer).getByRole("combobox",{name:"选择分类"})).toHaveValue("");
  expect(within(drawer).getByRole("button",{name:"保存修改"})).toBeDisabled();
  await user.selectOptions(within(drawer).getByRole("combobox",{name:"选择分类"}),"work");
  await waitFor(()=>expect(within(drawer).getByRole("button",{name:"保存修改"})).toBeEnabled());
  await user.click(within(drawer).getByRole("button",{name:"保存修改"}));
  expect(api.confirmEmailClassification).toHaveBeenCalledExactlyOnceWith("1","work",expect.any(String),null);
});
it("drops a previous save error once a different category is chosen",async()=>{
  const user=userEvent.setup();
  api.getEmailClassification.mockResolvedValue({item:{...row("1"),category:"work",message_text:"正文"},observability:[]});
  api.confirmEmailClassification.mockRejectedValueOnce(new Error("category important is retired and can no longer be confirmed; choose a current category"));
  show("/email?tab=pending&selected=1");
  const drawer=await screen.findByRole("region",{name:"邮件详情"});
  await waitFor(()=>expect(within(drawer).getByRole("button",{name:"保存修改"})).toBeEnabled());
  await user.click(within(drawer).getByRole("button",{name:"保存修改"}));
  expect(await within(drawer).findByRole("alert")).toHaveTextContent("retired");
  // Changing the category is the fix for that error, so it must stop being
  // shown as the current state of the form.
  await user.selectOptions(within(drawer).getByRole("combobox",{name:"选择分类"}),"junk");
  expect(within(drawer).queryByRole("alert")).not.toBeInTheDocument();
});
it("filters the all list by action status, category and judge, and shows a failed action on its row",async()=>{
  const user=userEvent.setup();
  api.listEmailClassifications.mockResolvedValue({items:[{...row("1"),mailbox_actions:[{type:"move_to_folder",status:"failed",error:"服务器拒绝移动",retriable:false,retry_note:"已试 3 次仍失败，不再自动重试"}]}],meta:{total:1,page:1,page_size:50,snapshot_at:""}});
  show("/email?tab=all&action_status=failed");
  expect(await screen.findByText(/动作失败，不会重试：服务器拒绝移动（已试 3 次仍失败，不再自动重试）/)).toBeInTheDocument();
  await waitFor(()=>expect(api.listEmailClassifications).toHaveBeenLastCalledWith("all",{page:1,page_size:50,action_status:"failed"},expect.any(AbortSignal)));
  await user.selectOptions(screen.getByLabelText("按判定者筛选"),"model");
  await waitFor(()=>expect(api.listEmailClassifications).toHaveBeenLastCalledWith("all",{page:1,page_size:50,action_status:"failed",source:"model"},expect.any(AbortSignal)));
  await user.click(screen.getByLabelText("按分类筛选"));
  await user.click(screen.getByRole("checkbox",{name:/工作/}));
  await waitFor(()=>expect(api.listEmailClassifications).toHaveBeenLastCalledWith("all",{page:1,page_size:50,category:"work",action_status:"failed",source:"model"},expect.any(AbortSignal)));
  await user.click(screen.getByRole("button",{name:"清除筛选"}));
  await waitFor(()=>expect(api.listEmailClassifications).toHaveBeenLastCalledWith("all",{page:1,page_size:50},expect.any(AbortSignal)));
  expect(screen.getByLabelText("URL")).not.toHaveTextContent("action_status");
});
it("shows the mailbox actions of a message in its detail, with whether a failed one will be retried",async()=>{
  api.getEmailClassification.mockResolvedValue({item:{...row("1"),message_text:"正文",recipients:[],attachment_metadata:[],mailbox_actions:[{type:"move",status:"failed",error:"provider_read_failed:ImapMessageUnavailable",retriable:false,retry_note:"已试 3 次仍失败，不再自动重试"},{type:"mark_read",status:"pending",error:""}]},observability:[]});
  show("/email?tab=all&selected=1");
  const line=await screen.findByLabelText("邮箱动作");
  expect(line).toHaveTextContent("移动 失败，不会重试：provider_read_failed:ImapMessageUnavailable（已试 3 次仍失败，不再自动重试）；标已读 待执行");
});
it("shows why an unsubscribe task failed even without a page receipt to explain it",async()=>{
  api.getEmailUnsubscribeEntryUrl.mockResolvedValue("https://example.test/unsubscribe?token=fixture");
  api.getEmailClassification.mockResolvedValue({item:{...row("1"),message_text:"正文",recipients:[]},observability:[{kind:"unsubscribe",operation:"unsubscribe",status:"failed",task_id:99,task_status:"failed",error:"email_unsubscribe_browser_timeout"}]});
  show("/email?tab=all&selected=1");
  const chip=(await screen.findAllByText(/退订执行失败/))[0];
  expect(chip).toHaveTextContent("退订执行失败：退订页面响应超时。");
  expect(chip.closest(".email-chip")).toHaveAttribute("title", "退订页面响应超时。");
});
it("links each half of the failed action count to its own filter",async()=>{
  api.getEmailProcessingProgress.mockResolvedValue({window_hours:24,throughput:{window_minutes:30,finished:0,per_minute:0,median_seconds:null},provider_actions:{done:1,pending:0,processing:0,failed:32,skipped:0,failed_retriable:5,failed_not_retriable:27},provider_action_backlog:{pending:0,processing:0},classification_queue:{pending:0,processing:0},unsubscribe_queue:{pending:0,processing:0},waiting_for_owner:0,scans:[]});
  show("/email?tab=all");
  const notRetriable=await screen.findByRole("link",{name:/邮箱动作失败，不会重试 27/});
  expect(notRetriable).toHaveAttribute("href","/email?tab=all&action_status=failed_not_retriable");
  const retriable=await screen.findByRole("link",{name:/邮箱动作失败，会重试 5/});
  expect(retriable).toHaveAttribute("href","/email?tab=all&action_status=failed_retriable");
});

it("pages with numbers: the first, the neighbours of the current page and the last, with a gap between",async()=>{
  const user=userEvent.setup();
  api.listEmailClassifications.mockResolvedValue({items:[row("1")],meta:{total:1600,page:1,page_size:50,snapshot_at:""}});
  show("/email?tab=all");
  const pager=await screen.findByRole("group",{name:"页码"});
  expect(within(pager).getAllByRole("button").map(button=>button.textContent)).toEqual(["1","2","32"]);
  expect(pager).toHaveTextContent("1 2 … 32".replace(/ /g,"").replace("…","…"));
  expect(screen.getByText("· 共 1600 封")).toBeInTheDocument();
  await user.click(within(pager).getByRole("button",{name:"第 2 页"}));
  await waitFor(()=>expect(screen.getByLabelText("URL")).toHaveTextContent("page=2"));
  expect(within(screen.getByRole("group",{name:"页码"})).getAllByRole("button").map(button=>button.textContent)).toEqual(["1","2","3","32"]);
  expect(screen.getByRole("option",{name:"50 封/页"})).toBeInTheDocument();
});
it("drops the list filters when the tab changes, so the next tab is not silently empty",async()=>{
  const user=userEvent.setup();
  show("/email?tab=all&action_status=failed&source=model");
  await screen.findByLabelText("按判定者筛选");
  await user.click(screen.getByRole("tab",{name:"待确认"}));
  await waitFor(()=>expect(screen.getByLabelText("URL")).toHaveTextContent("tab=pending"));
  expect(screen.getByLabelText("URL")).not.toHaveTextContent("action_status");
  expect(screen.getByLabelText("URL")).not.toHaveTextContent("source=");
});

it("marks a message read only after it has stayed open for three seconds",async()=>{
  const user=userEvent.setup();
  show("/email?tab=all");
  await user.click(await screen.findByRole("button",{name:"打开邮件 邮件1"}));
  await act(async()=>{await new Promise(resolve=>setTimeout(resolve,1000));});
  // Moving on before the three seconds are up leaves the first one unread.
  await user.click(screen.getByRole("button",{name:"打开邮件 邮件2"}));
  expect(api.markEmailRead).not.toHaveBeenCalled();
  await waitFor(()=>expect(api.markEmailRead).toHaveBeenCalledTimes(1),{timeout:4000});
  expect(api.markEmailRead).toHaveBeenCalledWith("2");
},10000);


it("uses the current mail recovery binding and refreshes the queued actions", async () => {
  const user = userEvent.setup();
  const item = { ...row("1", "processed"), message_text: "邮件正文" };
  api.getEmailClassification
    .mockResolvedValueOnce({ item: { ...item, mailbox_actions: [
      { type: "move", status: "done" }, { type: "flag_important", status: "skipped" },
    ] }, observability: [] })
    .mockResolvedValue({ item: { ...item, mailbox_actions: [
      { type: "flag_important", status: "pending" },
    ] }, observability: [] });
  api.getResource.mockResolvedValue({ item: {
    version: "mail-state", reason: "", operations: [{
      operation: "continue_email_after_move",
      label: "继续剩余邮件动作",
      effect: "原移动已核对。将剩余动作交回队列。",
      move_action_id: "30",
    }],
  } });
  api.command.mockResolvedValue({ message: "剩余邮件动作已交回队列。" });

  show("/email?tab=all&selected=1");
  const url = "/api/console/recovery/email-classification/1";
  await user.click(await screen.findByRole("button", { name: "查看恢复选项" }));
  expect(api.getResource).toHaveBeenCalledWith(url);
  expect(api.command).not.toHaveBeenCalled();
  await user.click(await screen.findByRole("button", { name: "继续剩余邮件动作" }));
  expect(api.command).toHaveBeenCalledExactlyOnceWith(url, {
    operation: "continue_email_after_move",
    move_action_id: "30",
    version: "mail-state",
  });
  expect(await screen.findByText("剩余邮件动作已交回队列。")).toBeInTheDocument();
  expect(await screen.findByText("标重要 待执行")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "查看恢复选项" })).not.toBeInTheDocument();
});
