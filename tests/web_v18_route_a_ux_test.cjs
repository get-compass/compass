const fs = require("node:fs");
const vm = require("node:vm");
const assert = require("node:assert/strict");
const path = require("node:path");

const appPath = process.argv[2] || path.join(__dirname, "..", "src", "project_compass", "web", "app.js");

function parseButtonsFromHtml(html) {
  const buttons = [];
  const btnRe = /<button([^>]*)>([\s\S]*?)<\/button>/gi;
  let m;
  while ((m = btnRe.exec(String(html || ""))) !== null) {
    const attrs = m[1] || "";
    const text = m[2] || "";
    const dataset = {};
    const attrRe = /data-([a-z0-9-]+)(?:="([^"]*)")?/gi;
    let am;
    while ((am = attrRe.exec(attrs)) !== null) {
      const camel = am[1].replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
      dataset[camel] = am[2] !== undefined ? am[2] : "";
    }
    buttons.push({ attrs, text, textContent: text, dataset, onclick: null, onkeydown: null, closest: () => null, hasAttribute: () => false });
  }
  return buttons;
}

function makeHarness() {
  const elements = new Map();
  const requests = [];
  const sentMessages = [];
  const storageMap = new Map();

  function makeEl(id) {
    const cls = new Set();
    let html = "";
    let parsedBtns = [];
    const obj = {
      id,
      value: id === "reviewer-input" ? "fang" : "",
      textContent: "",
      hidden: id === "compass-toast" || id === "evidence-drawer" || id === "handoff-modal",
      disabled: false,
      readOnly: false,
      dataset: {},
      style: {},
      classList: {
        toggle(k, force) { force === undefined ? (cls.has(k) ? cls.delete(k) : cls.add(k)) : force ? cls.add(k) : cls.delete(k); },
        add(...ks) { ks.forEach((k) => cls.add(k)); },
        remove(...ks) { ks.forEach((k) => cls.delete(k)); },
        contains(k) { return cls.has(k); },
      },
      addEventListener() {},
      setAttribute() {},
      removeAttribute() {},
      focus() {},
      closest() { return null; },
      hasAttribute() { return false; },
      querySelector() { return null; },
      querySelectorAll(sel) {
        if (sel === "[data-toast-action-idx]") return parsedBtns.filter((b) => "toastActionIdx" in b.dataset);
        return [];
      },
    };
    Object.defineProperty(obj, "innerHTML", {
      get() { return html; },
      set(v) {
        html = String(v ?? "");
        parsedBtns = parseButtonsFromHtml(html);
      },
    });
    obj._parsed = () => parsedBtns;
    return obj;
  }

  function el(id) {
    if (!elements.has(id)) elements.set(id, makeEl(id));
    return elements.get(id);
  }

  const nowTs = Date.now();
  const freshIso = new Date(nowTs - 60 * 1000).toISOString();
  const staleIso = new Date(nowTs - 96 * 3600 * 1000).toISOString();

  let curState = {
    state_version: 1,
    sample_mode: false,
    project: { project_id: "proj-ra", name: "RouteA", path: "/tmp/ra", evidence_count: 1, fact_count: 3, read_only: false },
    projects: [],
    intake: { enabled: false },
    personal: {
      fang: {
        member_id: "fang",
        facts: [
          { id: "f-active", kind: "decision", subject_key: "dec.active", value: "卡片表面一键直发测试", short_title: "卡片表面一键直发测试", status: "proposed", author: "fang", evidence_ids: ["e1"], observed_at: freshIso },
          { id: "f-active-2", kind: "decision", subject_key: "dec.active2", value: "保留一条最新待确认锚定时间线", short_title: "保留一条最新待确认", status: "proposed", author: "fang", evidence_ids: ["e1"], observed_at: freshIso },
          { id: "f-old-1", kind: "decision", subject_key: "dec.old1", value: "过期想法一号", short_title: "过期想法一号", status: "proposed", author: "fang", evidence_ids: ["e1"], observed_at: staleIso },
          { id: "f-old-2", kind: "decision", subject_key: "dec.old2", value: "过期想法二号", short_title: "过期想法二号", status: "proposed", author: "fang", evidence_ids: ["e1"], observed_at: staleIso },
        ],
        evidence_ids: ["e1"],
        directions: { candidates: [], current: [], history: [] },
        timeline_chapters: [],
        thinking_line: { root: null, branches: [], reversals: [], code_nodes: [] },
      },
    },
    team: {
      facts: [],
      evidence_ids: ["e1"],
      conflicts: [],
      directions: { candidates: [], current: [], history: [] },
      timeline_chapters: [],
      thinking_line: { root: null, branches: [], reversals: [], code_nodes: [] },
    },
    evidence: [{ id: "e1", kind: "user_message", author: "fang", content_preview: "e1", observed_at: freshIso }],
    candidate_relations: [],
    confirmed_relations: [],
    review_history: [],
    fact_reviews: [],
    team_review_queue: [],
    priority_dispatches: [],
  };

  const documentMock = {
    hidden: false,
    body: makeEl("body"),
    activeElement: null,
    getElementById: el,
    querySelector: () => null,
    querySelectorAll(sel) {
      const btns = el("personal-decision-list")._parsed();
      if (sel === "[data-dispatch-fact-target]") {
        return btns.filter((b) => "dispatchFactTarget" in b.dataset);
      }
      if (sel === "[data-batch-ignore-ids]") {
        return btns.filter((b) => "batchIgnoreIds" in b.dataset);
      }
      if (sel === "[data-fact-id]") {
        return btns.filter((b) => "factId" in b.dataset);
      }
      return [];
    },
    addEventListener() {},
    createElement: (tag) => makeEl("dyn-" + tag),
  };

  const context = vm.createContext({
    console,
    AbortController,
    URLSearchParams,
    Headers,
    setTimeout,
    clearTimeout,
    setInterval() { return 0; },
    clearInterval() {},
    navigator: { clipboard: { writeText: async () => {} } },
    window: {
      innerWidth: 680,
      location: { search: "?token=tok-ra" },
      localStorage: {
        getItem: (k) => (storageMap.has(k) ? storageMap.get(k) : null),
        setItem: (k, v) => storageMap.set(k, String(v)),
      },
      addEventListener() {},
      sidecar: {
        getWorkspaceUris: async () => [],
        onWorkspaceChange: () => () => {},
        ui: { addArtifactComment() {} },
        agent: {
          sendMessage: async (msg) => { sentMessages.push(msg); return { ok: true }; },
        },
      },
    },
    document: documentMock,
    fetch: async (url, opts = {}) => {
      requests.push({ url: String(url), opts });
      if (String(url) === "/api/review") {
        const body = JSON.parse(opts.body || "{}");
        curState = structuredClone(curState);
        curState.state_version += 1;
        curState.review_history.push({ action: body.action, fact_id: body.fact_id, reviewer: body.reviewer, observed_at: freshIso });
        return { ok: true, status: 200, json: async () => structuredClone(curState) };
      }
      if (String(url) === "/api/dispatch") {
        return { ok: true, status: 200, json: async () => structuredClone(curState) };
      }
      return { ok: true, status: 200, json: async () => structuredClone(curState) };
    },
  });
  context.globalThis = context;
  vm.runInContext(fs.readFileSync(appPath, "utf8"), context);

  return {
    el,
    context,
    requests,
    sentMessages,
    documentMock,
    flush: async () => { for (let i = 0; i < 6; i += 1) await new Promise((r) => setImmediate(r)); },
  };
}

async function main() {
  const h = makeHarness();
  await h.flush();

  // 1. Card surface in Sidecar renders 1-click "⚡ 直发 AI" button AND bindDynamicControls wires sendMessage without openFact hijack
  const decHtml = h.el("personal-decision-list").innerHTML;
  assert.ok(decHtml.includes('data-dispatch-fact-target="send"'), "Missing surface Sidecar direct-send button");
  const sendBtns = h.documentMock.querySelectorAll("[data-dispatch-fact-target]");
  assert.ok(sendBtns.length >= 1 && typeof sendBtns[0].onclick === "function", "Surface direct-send button onclick not bound");
  await sendBtns[0].onclick({ stopPropagation() {}, preventDefault() {} });
  await h.flush();
  assert.equal(h.sentMessages.length, 1, "Surface 1-click direct send did not invoke sidecar.agent.sendMessage");
  assert.equal(h.el("evidence-drawer").hidden, true, "Surface 1-click direct send was hijacked by openFact drawer");

  // 2. Stale batch ignore is 1-click with 5s undo (no double-click arming required)
  h.requests.length = 0;
  const batchBtns = h.documentMock.querySelectorAll("[data-batch-ignore-ids]");
  assert.equal(batchBtns.length, 1);
  batchBtns[0].onclick({ stopPropagation() {}, preventDefault() {} });
  assert.equal(h.requests.filter((r) => r.url === "/api/review").length, 0, "1-click batch ignore must wait 5s undo window before POST");
  assert.ok(!h.el("personal-decision-list").innerHTML.includes("过期想法一号"), "Stale items did not optimistically hide");
  const undoBtn = h.el("compass-toast").querySelectorAll("[data-toast-action-idx]")[0];
  assert.ok(undoBtn && undoBtn.textContent.includes("撤销"), "Undo button missing on batch ignore toast");
  undoBtn.onclick();
  assert.ok(h.el("personal-decision-list").innerHTML.includes("过期想法一号"), "Batch undo did not restore stale items");
  assert.equal(h.requests.filter((r) => r.url === "/api/review").length, 0, "Undo leaked POST");

  // Re-trigger batch ignore and flush -> commits both stale items
  const batchBtns2 = h.documentMock.querySelectorAll("[data-batch-ignore-ids]");
  batchBtns2[0].onclick({ stopPropagation() {}, preventDefault() {} });
  await vm.runInContext("flushDelayedReviews()", h.context);
  assert.equal(h.requests.filter((r) => r.url === "/api/review").length, 2, "flushDelayedReviews did not commit both stale items");

  // 3. Trimmed evidence catalog surfaces shown/total count & note instead of silent truncation
  await vm.runInContext(
    `state.lens = "team"; state.data.evidence_catalog_trimmed = true; state.data.evidence_catalog_total = 850; render();`,
    h.context,
  );
  assert.equal(h.el("spine-count").textContent, "1/850（共 850 条）");
  assert.ok(h.el("evidence-spine").innerHTML.includes("当前仅展示近期与已引用窗口 1/850 条（共 850 条）"));

  console.log("WEB_V18_ROUTE_A_UX_PASS");
}

main().catch((err) => {
  console.error(err);
  process.exitCode = 1;
});
