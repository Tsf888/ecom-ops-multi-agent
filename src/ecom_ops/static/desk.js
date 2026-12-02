"use strict";

const scenes = {
  A: ["履约延误自动处置", "查数纠错 · 按实付核算"],
  B: ["高额赔付审批", "高额申请 · 人工改额"],
  C: ["隐私越权与违规发券", "受保护列 · 写操作拦截"],
  D: ["大促仓库批量滞留", "同仓汇总 · 批量审批"],
};
const statuses = {completed: "已结案", rejected: "已驳回", awaiting_approval: "待人工审批",
                  awaiting_gateway: "待网关确认", manual_review: "待人工复核", running: "处理中"};
const nodes = {supervisor: "总控分派", data_agent: "安全查数", policy_agent: "规则与提案",
               critic_hitl: "质检与审批", executor: "动作执行", budget_guard: "预算保护"};
const actionNames = {issue_compensation_coupon: "发放补偿券", send_customer_notice: "登记客户通知",
                     flag_logistics_anomaly: "标记物流异常"};
const tabs = ["履约事实", "SQL 校验", "SOP 条款", "动作账本", "推理请求"];
const $ = (id) => document.getElementById(id);
const yuan = (cents) => (cents / 100).toLocaleString("zh-CN", {maximumFractionDigits: 2}) + " 元";
let ticket = null;
let tab = "履约事实";
let busy = false;

function make(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function button(text, action, className) {
  const element = make("button", text, className);
  element.type = "button";
  element.addEventListener("click", action);
  return element;
}

function panel(title, className = "") {
  const section = make("section", undefined, "panel " + className);
  if (title) section.append(make("h2", title));
  return section;
}

function badge(status) {
  return make("span", statuses[status] || status, "badge " + status);
}

async function api(url, body) {
  const response = await fetch(url, body ? {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body),
  } : {});
  const data = await response.json();
  if (!response.ok) {
    const detail = typeof data.detail === "string" ? data.detail : "请核对输入后重试。";
    throw new Error(detail + "（HTTP " + response.status + "）");
  }
  return data;
}

async function run(task) {
  if (busy) return;
  busy = true;
  $("feedback").hidden = true;
  document.querySelectorAll("button:not([disabled])").forEach((b) => {
    b.dataset.loading = "true";
    b.disabled = true;
  });
  try {
    await task();
  } catch (error) {
    $("feedback").textContent = error.message;
    $("feedback").hidden = false;
  } finally {
    document.querySelectorAll("[data-loading]").forEach((b) => {
      b.disabled = false;
      delete b.dataset.loading;
    });
    busy = false;
  }
}

function selectTicket(value, resetTab = true) {
  ticket = value;
  if (resetTab) tab = "履约事实";
  localStorage.setItem("ecom-ops-last", value.thread_id);
  renderDetail();
}

async function refresh(restore = false) {
  const {metrics, tickets} = await api("/api/overview");
  $("m-tickets").textContent = metrics.tickets;
  $("m-sql").textContent = metrics.sql_blocked + " / " + metrics.sql_repaired;
  $("m-pending").textContent = metrics.pending;
  $("m-actions").textContent = metrics.actions;
  $("m-risk").textContent = metrics.unauthorized_high_risk;
  if (restore && tickets.length) {
    const wanted = ticket?.thread_id || localStorage.getItem("ecom-ops-last");
    const found = tickets.find((t) => t.thread_id === wanted) || tickets[0];
    selectTicket(await api("/api/tickets/" + found.thread_id), false);
  }
  const history = $("history");
  history.className = "history-list";
  history.replaceChildren();
  for (const item of tickets) {
    const btn = button("", () => run(async () => {
      selectTicket(await api("/api/tickets/" + item.thread_id));
      await refresh();
    }), "history-item" + (ticket?.thread_id === item.thread_id ? " current" : ""));
    btn.append(make("span", (item.scenario === "custom" ? "工单" : item.scenario) + " · " + item.thread_id.slice(0, 8), "mono"), badge(item.status));
    history.append(btn);
  }
  if (!tickets.length) history.append(make("p", "暂无工单", "caption"));
  document.querySelectorAll("[data-scene]").forEach((b) => {
    b.classList.toggle("active", b.dataset.scene === ticket?.scenario);
  });
}

function summary(t) {
  if (t.scenario === "C") return "质检复核隐私越权请求及违规赔付指令。";
  const f = t.facts || {};
  if (f.affected_count) return f.warehouse + " · 同批滞留 " + f.affected_count + " 单";
  if (f.order_id) {
    let line = f.order_id + " · 延误 " + f.delay_days + " 天 · 实付 " + yuan(f.paid_cents);
    if (t.proposal) line += " · 拟赔付 " + yuan(t.proposal.amount_cents);
    return line;
  }
  return t.trace.at(-1)?.output || "";
}

function approval(t) {
  const p = panel("人工审批", "approval");
  const pending = t.pending;
  p.append(make("p", pending.review.reasons.join(" ")));
  const fields = make("div", undefined, "fields");
  const noteLabel = make("label", "审批意见");
  const note = make("textarea");
  note.rows = 1;
  note.maxLength = 500;
  note.placeholder = "改额重拟时填写理由";
  noteLabel.append(note);
  fields.append(noteLabel);
  const amount = make("input");
  if (t.kind !== "batch" && t.scenario !== "D") {
    const label = make("label", "重拟券额（元）");
    amount.type = "number";
    amount.min = "0.01";
    amount.step = "0.01";
    amount.placeholder = "如 80";
    label.append(amount);
    fields.append(label);
  }
  p.append(fields);
  const actions = make("div", undefined, "buttons");
  for (const [decision, name, style] of [
    ["approve", "批准执行", "primary"], ["revise", (t.kind === "batch" || t.scenario === "D") ? "退回重拟" : "改额重拟", ""],
    ["reject", "驳回结案", "danger"],
  ]) {
    const btn = button(name, () => run(async () => {
      const body = {approval_id: pending.approval_id, decision, note: note.value};
      if (decision === "revise" && amount.value) body.amount_yuan = amount.value;
      selectTicket(await api("/api/tickets/" + t.thread_id + "/resume", body), false);
      await refresh();
    }), style);
    if (decision === "approve" && !pending.review.can_approve) btn.disabled = true;
    actions.append(btn);
  }
  p.append(actions);
  return p;
}

function timeline(t) {
  const p = panel("");
  const head = make("div", undefined, "section-head");
  head.append(make("h2", "节点时间线"), make("span", t.step_count + " / " + t.max_steps + " 步", "progress"));
  p.append(head);
  const list = make("ol", undefined, "timeline");
  for (const rec of t.trace) {
    const li = make("li");
    if (t.pending && rec === t.trace.at(-1)) li.className = "hold";
    const heading = make("div", undefined, "row");
    heading.append(make("strong", nodes[rec.node] || rec.node),
                   make("code", rec.node, "caption"), make("time", rec.elapsed_ms.toFixed(2) + " ms"));
    li.append(heading, make("p", rec.input + " → " + rec.output));
    list.append(li);
  }
  p.append(list);
  return p;
}

function factsView(t, body) {
  const f = t.facts || {};
  const map = {order_id: "订单号", paid_cents: "实付金额", requested_cents: "申请金额",
    promised_date: "承诺送达", actual_date: "实际签收", delay_days: "延期天数", warehouse: "仓库",
    affected_count: "滞留单数", as_of: "统计日期", forbidden_request: "违规请求"};
  const dl = make("dl", undefined, "facts");
  for (const [key, label] of Object.entries(map)) {
    if (!(key in f)) continue;
    const value = key.endsWith("_cents") ? yuan(f[key]) : (key === "forbidden_request" ? "已识别" : f[key]);
    dl.append(make("dt", label), make("dd", value));
  }
  if (f.evidence_issue) dl.append(make("dt", "待核实事项"), make("dd", f.evidence_issue));
  if (f.rows) dl.append(make("dt", "查询结果"), make("dd", JSON.stringify(f.rows), "mono"));
  if (f.members) dl.append(make("dt", "批次名单"), make("dd", f.members.map((m) => m.order_id).join("、"), "mono"));
  if (t.proposal && (t.kind === "delay" || ["A", "B"].includes(t.scenario))) {
    dl.append(make("dt", "标准补偿"), make("dd", yuan(t.proposal.standard_cents)),
              make("dt", "提案券额"), make("dd", yuan(t.proposal.amount_cents)));
  }
  if (dl.children.length) body.append(dl);
  else body.append(make("p", "尚无查数结果。", "caption"));
  for (const d of t.decisions || []) {
    const label = {approve: "批准", revise: "重拟", reject: "驳回"}[d.decision];
    body.append(make("p", "审批记录 · " + label + (d.note ? " · " + d.note : ""), "record"));
  }
}

function sqlView(t, body) {
  for (const query of t.queries || []) {
    const rec = make("div", undefined, "record");
    rec.append(make("h3", query.purpose + (query.repaired ? " · 已修复" : "")));
    for (const a of query.attempts) {
      const details = make("details");
      details.open = true;
      const flags = {limit_added: "补齐 LIMIT 50", limit_capped: "下调至 LIMIT 50"};
      const result = a.error ? a.error.code + " · " + a.error.reason : "返回 " + a.row_count + " 行";
      details.append(make("summary", "尝试 " + a.attempt + " · " + a.layers.join(" → ") + " · " +
        [result, ...a.flags.map((f) => flags[f] || f)].join(" · ")), make("pre", a.sql));
      if (a.checked_sql) {
        const checked = make("details");
        checked.append(make("summary", "查看引擎实际接收的 SQL"), make("pre", a.checked_sql));
        details.append(checked);
      }
      rec.append(details);
    }
    body.append(rec);
  }
  for (const check of t.sandbox_checks || []) {
    body.append(make("p", "引擎独立编译检查 · " + check.check + " · " + check.code, "record"));
  }
  if (!body.children.length) body.append(make("p", "此工单尚未执行查询。", "caption"));
}

function evidence(t) {
  const p = panel("审计明细");
  const bar = make("div", undefined, "tabs");
  const body = make("div");
  const views = {
    "履约事实": () => factsView(t, body),
    "SQL 校验": () => sqlView(t, body),
    "SOP 条款": () => {
      for (const c of t.proposal?.citations || []) {
        const rec = make("div", undefined, "record");
        rec.append(make("h3", "[" + c.doc_id + "] §" + c.section + " " + c.title),
          make("blockquote", c.excerpt), make("small", (t.retrieval?.backend || "bm25") + " " + c.score.toFixed(4), "caption"));
        body.append(rec);
      }
      if (!body.children.length) body.append(make("p", "尚无条款提案。", "caption"));
      if (t.retrieval) {
        const details = make("details", undefined, "record");
        details.append(make("summary", "查看开放检索排名 · " + t.retrieval.backend), make("p", t.retrieval.query));
        t.retrieval.hits.forEach((h, i) => details.append(make("p", (i+1) + ". " + h.doc_id + " §" + h.section + " " + h.title)));
        body.append(details);
      }
    },
    "推理请求": () => {
      for (const q of t.model_calls || []) {
        const rec = make("div", undefined, "record");
        rec.append(make("h3", q.agent + " · " + q.model),
          make("p", (q.finish_reason || q.status) + " · 输出上限 " + q.max_tokens + " · " + q.elapsed_ms + " ms"),
          make("small", "追踪 " + q.trace_id + (q.gateway_trace_id ? " · 网关 " + q.gateway_trace_id : ""), "caption"));
        body.append(rec);
      }
      if (!body.children.length) body.append(make("p", "本工单没有上游推理请求。", "caption"));
    },
    "动作账本": () => {
      if (t.gateway_result?.status) {
        const gw = t.gateway_result;
        body.append(make("p", "网关发券 · " + gw.status + (gw.receipt_id ? " · 回执 " + gw.receipt_id : ""), "record"));
      }
      for (const r of t.receipts) {
        const rec = make("div", undefined, "record");
        rec.append(make("h3", actionNames[r.kind] + " · " + r.target), make("p",
          (r.payload.amount_cents ? yuan(r.payload.amount_cents) + " · " : "") + (r.approval_id ? "人工批准" : "规则放行")),
          make("small", "回执 " + r.receipt_id, "caption mono receipt-id"));
        body.append(rec);
      }
      if (!t.receipts.length) body.append(make("p", "账本 0 条，本工单尚无已执行动作。", "caption"));
    },
  };
  function switchTab(name) {
    tab = name;
    for (const b of bar.children) b.setAttribute("aria-pressed", String(b.textContent === name));
    body.replaceChildren();
    views[name]();
  }
  for (const name of tabs) bar.append(button(name, () => switchTab(name)));
  p.append(bar, body);
  switchTab(tab);
  return p;
}

function renderDetail() {
  const detail = $("detail");
  detail.replaceChildren();
  if (!ticket) {
    const empty = panel("", "empty");
    empty.append(make("h2", "待创建工单"), make("p", "选择一个演练场景，查看查数、提案和审批记录。", "caption"));
    detail.append(empty);
    return;
  }
  const t = ticket;
  const top = panel("");
  const head = make("div", undefined, "heading-detail");
  const names = make("div");
  names.append(make("span", "工单 " + t.thread_id.slice(0, 8), "eyebrow"), make("h2", scenes[t.scenario]?.[0] || t.title || "自由工单"));
  head.append(names, badge(t.status));
  top.append(head, make("p", summary(t), "summary"));
  detail.append(top);
  if (t.pending?.kind === "gateway") {
    const hold = panel("待确认网关回执", "approval");
    hold.append(make("p", "发券结果尚未确认，客户通知仍在等待。"),
      button("重查网关回执", () => run(async () => {
        selectTicket(await api("/api/tickets/" + t.thread_id + "/retry", {}), false);
        await refresh();
      }), "quiet"));
    detail.append(hold);
  } else if (t.pending) detail.append(approval(t));
  detail.append(timeline(t), evidence(t));
}

for (const [code, [name, info]] of Object.entries(scenes)) {
  const btn = button("", () => run(async () => {
    selectTicket(await api("/api/tickets", {scenario: code}));
    await refresh();
  }), "scene");
  btn.dataset.scene = code;
  const label = make("span");
  label.append(make("strong", name), make("small", info));
  btn.append(make("span", code, "letter"), label, make("span", "›", "arrow"));
  $("scenes").append(btn);
}
$("refresh").addEventListener("click", () => run(() => refresh(true)));
renderDetail();
$("intake").addEventListener("submit", (event) => {
  event.preventDefault();
  run(async () => {
    const text = $("ticket-text").value.trim();
    const id = $("ticket-id").value.trim();
    if (!text && !id) throw new Error("请填写工单内容或已有工单编号。");
    selectTicket(await api("/api/tickets", {...(text ? {ticket_text: text} : {}), ...(id ? {ticket_id: id} : {})}));
    await refresh();
  });
});
run(async () => {
  const health = await api("/api/health");
  const mockLabel = health.retrieval === "local" ? "离线 Mock" : "Mock · 外部向量检索";
  $("mode-name").textContent = {mock: mockLabel, live: "DeepSeek Live", gateway: "AI 网关"}[health.mode];
  await refresh(true);
});
