"use strict";

const byId = id => document.getElementById(id);
const fragment = new URLSearchParams(location.hash.slice(1));
if (fragment.has("key")) {
  sessionStorage.setItem("car-session", fragment.get("key"));
  history.replaceState(null, "", location.pathname);
}
const token = sessionStorage.getItem("car-session");
const labels = {
  watching: "观察中", waiting: "等待额度", waiting_network: "等待网络", starting: "正在恢复", running: "执行中",
  waiting_writer: "等待会话释放", waiting_reserve: "额度保留中",
  completed: "已完成", stopped: "已停止", attention: "需检查",
};
const terminal = new Set(["completed", "stopped", "attention"]);
const active = new Set(["watching", "starting", "running"]);
const quotaWaiting = new Set(["waiting", "waiting_reserve"]);
const reserveInput = byId("quota-reserve");
const timeFormat = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit",
});
let latest;
let filter = "all";
let taskSignature;
let candidateSignature;
let quotaSignature;
let resetSignature;
let busy = 0;

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

async function request(path, body) {
  const headers = { Authorization: "Bearer " + token };
  const options = { headers, cache: "no-store" };
  if (body !== undefined) {
    options.method = "POST";
    headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  const data = await response.json();
  if (!response.ok) {
    if (response.status === 401) {
      byId("dashboard").hidden = true;
      byId("locked").hidden = false;
      sessionStorage.removeItem("car-session");
    }
    throw new Error(data.error);
  }
  return data;
}

function message(text, error = false, target = byId("status")) {
  target.textContent = text;
  target.classList.toggle("error", error);
}

function countdown(timestamp) {
  const seconds = Math.ceil(timestamp - Date.now() / 1000);
  if (seconds <= 0) return "等待服务端确认";
  const days = Math.floor(seconds / 86400);
  const hours = Math.floor(seconds % 86400 / 3600);
  const minutes = Math.floor(seconds % 3600 / 60);
  const parts = [];
  if (days) parts.push(days + " 天");
  if (hours) parts.push(hours + " 小时");
  if (minutes) parts.push(minutes + " 分");
  return parts.length ? parts.join(" ") : "不足 1 分钟";
}

function tick() {
  for (const node of document.querySelectorAll("[data-time]")) {
    node.textContent = countdown(Number(node.dataset.time));
  }
  if (!latest) return;
  if (latest.quotaError) {
    byId("quota-meta").textContent = latest.quotaError;
  } else if (latest.quota) {
    const last = timeFormat.format(new Date(latest.quota.at * 1000));
    const next = latest.quotaDue ? "下次自动检查 " + countdown(latest.quotaDue) : "";
    byId("quota-meta").textContent = [last + " 更新", next].filter(Boolean).join(" · ");
  }
}

function rangeLabel(window) {
  if (window.minutes === 300) return "五小时额度";
  if (window.minutes === 10080) return "每周额度";
  if (window.key === "individual") return "个人额度";
  if (window.minutes >= 1440) return window.minutes / 1440 + " 天额度";
  if (window.minutes) return window.minutes + " 分钟额度";
  return window.key === "primary" ? "主要额度" : "次要额度";
}

function renderQuota(data) {
  const signature = JSON.stringify(data.quota);
  if (signature === quotaSignature) return;
  quotaSignature = signature;
  const grid = byId("quota");
  grid.replaceChildren();
  const buckets = Object.entries(data.quota?.buckets || {});
  buckets.sort(([left], [right]) => Number(right === "codex") - Number(left === "codex"));
  for (const [id, bucket] of buckets) {
    const name = bucket.name || bucket.model || id;
    for (const window of bucket.windows) {
      const label = (id === "codex" ? "" : name + " · ") + rangeLabel(window);
      const card = element("article", undefined, "quota-card");
      card.dataset.full = String(window.used >= 100 || Boolean(bucket.reached) || bucket.spend);
      const head = element("div", undefined, "quota-card-top");
      const remaining = Math.max(0, 100 - window.used);
      head.append(element("h3", label), element("strong", remaining.toFixed(0) + "%"));
      const bar = element("progress");
      bar.max = 100;
      bar.value = remaining;
      bar.setAttribute("aria-label", label + "剩余百分比");
      const reset = element("p");
      if (typeof window.reset === "number") {
        const left = element("span");
        left.dataset.time = String(window.reset);
        reset.append("重置 " + timeFormat.format(new Date(window.reset * 1000)) + " · ", left);
      } else {
        reset.textContent = "服务端未报告重置时间";
      }
      card.append(head, bar, reset);
      grid.append(card);
    }
    if (bucket.spend || bucket.reached || !bucket.windows.length) {
      const blocked = bucket.spend || bucket.reached;
      const label = id === "codex" ? "Codex 额度" : name;
      const card = element("article", undefined, "quota-card");
      card.dataset.full = String(Boolean(blocked));
      card.append(element("h3", label), element("p", blocked ? "服务端报告额度或消费上限已达" : "服务端未提供可显示的额度窗口"));
      grid.append(card);
    }
  }
  if (!grid.children.length) grid.append(element("p", "等待 App Server 返回订阅额度。", "empty"));
}

const resetTime = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", month: "numeric", day: "numeric",
  hour: "2-digit", minute: "2-digit", second: "2-digit",
});
const resetOutcomes = {
  reset: "已使用", alreadyRedeemed: "已使用", nothingToReset: "当前额度不符合重置条件",
  noCredit: "服务端确认卡不可用", pending: "结果待确认", unconfirmed: "结果待确认",
  rejected: "服务端拒绝使用", unsupported: "当前 App Server 不支持使用",
};

function renderResets(data) {
  const cards = data.resetCards;
  if (!cards) return;
  const signature = JSON.stringify(cards);
  if (signature === resetSignature) return;
  resetSignature = signature;
  const toggle = byId("reset-auto");
  toggle.textContent = cards.enabled ? "关闭临期自动使用" : "开启临期自动使用";
  toggle.setAttribute("aria-pressed", String(cards.enabled));
  toggle.disabled = !cards.supported;
  const meta = [];
  if (typeof cards.available === "number") meta.push("可用 " + cards.available + " 张");
  else meta.push("等候服务端返回重置卡");
  if (cards.nextAt) meta.push("下次尝试 " + resetTime.format(new Date(cards.nextAt * 1000)));
  if (cards.missingDetails) meta.push(cards.missingDetails + " 张待服务端返回明细");
  byId("reset-meta").textContent = meta.join(" · ");
  const list = byId("reset-expiries");
  list.replaceChildren();
  for (const card of cards.cards) {
    const expiry = card.expiresAt ? resetTime.format(new Date(card.expiresAt * 1000)) + " 到期" : "无到期时间";
    const outcome = resetOutcomes[card.status];
    const advance = card.leadSeconds > 60 ? "提前 " + card.leadSeconds / 60 + " 分钟尝试" : "";
    list.append(element("li", [expiry, advance, outcome].filter(Boolean).join(" · ")));
  }
  byId("reset-result").textContent = cards.last ?
    resetTime.format(new Date(cards.last.at * 1000)) + " · " + (resetOutcomes[cards.last.outcome] || "结果待确认") : "";
}

const candidateReasons = { quota: "额度中断", network: "网络中断" };

function candidateCard(item) {
  const card = element("article", undefined, "candidate");
  const head = element("div", undefined, "candidate-head");
  const badge = element("span", candidateReasons[item.reason] || "中断", "badge");
  badge.dataset.reason = item.reason;
  head.append(element("h3", item.title), badge);
  const path = [item.cwd, item.model].filter(Boolean).join(" · ");
  const when = item.updatedAt ? timeFormat.format(new Date(item.updatedAt * 1000)) : "时间未知";
  const detail = element("p", when + " 中断 · 后台自动检测", "candidate-detail");
  const actions = element("div", undefined, "candidate-actions");
  actions.append(
    button("授权续跑", () => action("/api/enroll", { id: item.id, value: 3 },
      "已授权，额度恢复后会在原会话中继续。")),
    button("忽略", () => action("/api/ignore", { id: item.id }, "已忽略此会话，后续扫描不会再把它列为候选。")),
  );
  card.append(head, element("p", path, "task-path"), detail, actions);
  return card;
}

function renderCandidates(data) {
  const list = data.candidates || [];
  const signature = JSON.stringify([list, data.discoverAt]);
  if (signature === candidateSignature) return;
  candidateSignature = signature;
  const meta = [list.length ? list.length + " 个中断会话待授权" : "未发现中断会话"];
  if (data.discoverAt) meta.push("上次检查 " + timeFormat.format(new Date(data.discoverAt * 1000)));
  byId("candidates-meta").textContent = meta.join(" · ");
  const target = byId("candidates");
  if (list.length) {
    target.replaceChildren(...list.map(candidateCard));
  } else {
    const empty = element("div", undefined, "empty");
    empty.append(element("p",
      "后台每分钟检查本机最近的 Codex 会话。因额度或网络中断的回合会列在这里，可直接授权续跑，无需先手动添加。"));
    target.replaceChildren(empty);
  }
}

function taskMatches(task) {
  if (filter === "all") return true;
  if (filter === "active") return active.has(task.state);
  if (filter === "waiting") return quotaWaiting.has(task.state);
  if (filter === "other") return ["stopped", "attention"].includes(task.state);
  return task.state === filter;
}

function button(label, action, className = "task-action") {
  const node = element("button", label, className);
  node.type = "button";
  node.addEventListener("click", () => perform(node, action));
  return node;
}

async function perform(node, action, target) {
  node.disabled = true;
  busy += 1;
  try {
    await action();
  } catch (error) {
    message(error.message || "无法连接本机服务。", true, target);
  } finally {
    busy -= 1;
    node.disabled = false;
  }
}

async function action(path, body, success) {
  const state = await request(path, body);
  render(state);
  message(success);
}

async function showLogs(task) {
  const logs = await request("/api/logs/" + task.id);
  byId("logs-title").textContent = task.title + " · " + task.id;
  const rows = byId("logs-list");
  rows.replaceChildren();
  for (const log of logs) {
    rows.append(element("li", timeFormat.format(new Date(log.at * 1000)) + " · " + log.message));
  }
  if (!logs.length) rows.append(element("li", "暂无日志"));
  byId("logs").showModal();
}

function taskCard(task) {
  const card = element("article", undefined, "task");
  const head = element("div", undefined, "task-head");
  const badge = element("span", labels[task.state], "badge");
  badge.dataset.state = task.state;
  head.append(element("h3", task.title), badge);
  const path = [task.cwd, task.model, task.effort, task.tier].filter(Boolean).join(" · ");
  const detail = element("p", task.detail, "task-detail");
  if (task.due && task.enabled &&
      (quotaWaiting.has(task.state) || ["waiting_network", "waiting_writer"].includes(task.state))) {
    const left = element("span");
    left.dataset.time = String(task.due);
    detail.append(" 下次检查 · ", left);
  }
  const controls = element("div", undefined, "task-actions");
  if (task.state === "waiting_writer" && task.enabled && !latest.paused) {
    controls.append(button("立即检查", () =>
      action("/api/recheck", { id: task.id }, "已安排立即复核会话状态。")));
  }
  const priorityLabel = element("label", "优先级");
  const priority = element("select");
  priority.setAttribute("aria-label", "优先级 · " + task.title);
  for (let i = 5; i >= 1; i -= 1) {
    const choice = element("option", String(i));
    choice.value = String(i);
    priority.append(choice);
  }
  priority.value = String(task.priority);
  priority.addEventListener("change", () => perform(priority, async () => {
    try {
      await action("/api/priority", { id: task.id, value: Number(priority.value) }, "已保存优先级。");
    } catch (error) {
      priority.value = String(task.priority);
      throw error;
    }
  }));
  priorityLabel.append(priority);
  controls.append(priorityLabel);
  if (!terminal.has(task.state)) {
    controls.append(button(task.enabled ? "关闭续跑" : "开启续跑", () =>
      action("/api/enable", { id: task.id, value: !task.enabled }, task.enabled ? "自动续跑已关闭。" : "自动续跑已开启。")));
    controls.append(button("停止任务", () => {
      if (window.confirm("停止跟踪此回合，并中断工具已启动的续跑回合？")) {
        return action("/api/stop", { id: task.id }, "已停止调度此回合。");
      }
      return undefined;
    }));
  } else {
    controls.append(button("跟踪新回合", () => {
      if (window.confirm("授权跟踪此会话中新开的桌面回合？")) {
        return action("/api/track_new", { id: task.id }, "已授权跟踪新回合。");
      }
      return undefined;
    }));
  }
  controls.append(button("查看日志", () => showLogs(task)));
  card.append(head, element("p", path, "task-path"), detail, controls);
  return card;
}

function render(data) {
  latest = data;
  const connected = Boolean(data.appServerVersion && !data.quotaError);
  const connectionState = { offline: "网络已断开", reconnecting: "正在重连 Codex" };
  byId("connection").textContent = connectionState[data.network] ||
    (connected ? "App Server 已连接" : "等待 App Server");
  byId("connection").dataset.connected = String(connected);
  byId("pause").textContent = data.paused ? "恢复调度" : "暂停全部";
  const activeCount = data.tasks.filter(task => active.has(task.state)).length;
  const waitingCount = data.tasks.filter(task => quotaWaiting.has(task.state)).length;
  const networkCount = data.tasks.filter(task => task.state === "waiting_network").length;
  const writerCount = data.tasks.filter(task => task.state === "waiting_writer").length;
  const pendingCount = (data.candidates || []).length;
  const overview = [activeCount + " 个执行中或观察中", waitingCount + " 个等待额度"];
  if (networkCount) overview.push(networkCount + " 个等待网络");
  if (writerCount) overview.push(writerCount + " 个等待会话释放");
  if (pendingCount) overview.push(pendingCount + " 个待授权");
  byId("overview").textContent = data.paused ? "队列已暂停 · 已启动的回合可继续执行" : overview.join(" · ");
  byId("tasks-meta").textContent = data.tasks.length + " 个已登记会话";
  renderQuota(data);
  const reserve = String(data.quotaReserve);
  if (reserveInput.value === reserveInput.defaultValue) reserveInput.value = reserve;
  reserveInput.defaultValue = reserve;
  renderResets(data);
  renderCandidates(data);
  const signature = JSON.stringify([filter, data.paused, data.tasks]);
  if (signature !== taskSignature) {
    taskSignature = signature;
    const visible = data.tasks.filter(taskMatches);
    const tasks = byId("tasks");
    if (visible.length) {
      tasks.replaceChildren(...visible.map(taskCard));
    } else {
      const empty = element("div", undefined, "empty");
      empty.append(element("h3", filter === "all" ? "还没有登记会话" : "此筛选下没有任务"));
      if (filter === "all") empty.append(element("p", "添加正在运行或因额度、网络中断的 Codex 会话。"));
      tasks.replaceChildren(empty);
    }
  }
  tick();
}

async function load() {
  if (busy || !token || byId("dashboard").hidden) return;
  try {
    render(await request("/api/status"));
  } catch (error) {
    message(error.message, true);
  }
}

async function showEnroll() {
  const select = byId("thread-options");
  select.replaceChildren(new Option("正在读取会话…", ""));
  byId("thread-id").value = "";
  message("", false, byId("enroll-message"));
  byId("enroll").showModal();
  try {
    const list = await request("/api/threads");
    select.replaceChildren(new Option("选择会话，或在下方手动输入", ""));
    for (const thread of list) select.append(new Option(thread.title, thread.id));
  } catch (error) {
    select.replaceChildren(new Option("可手动输入会话 ID", ""));
    message(error.message, true, byId("enroll-message"));
  }
}

byId("add").addEventListener("click", showEnroll);
byId("thread-options").addEventListener("change", event => {
  byId("thread-id").value = event.target.value;
});
byId("enroll-form").addEventListener("submit", event => {
  event.preventDefault();
  perform(event.submitter, async () => {
    const id = byId("thread-id").value.trim().toLowerCase();
    const value = Number(byId("initial-priority").value);
    await action("/api/enroll", { id, value }, "会话已登记。");
    byId("enroll").close();
  }, byId("enroll-message"));
});
for (const control of document.querySelectorAll("[data-close]")) {
  control.addEventListener("click", () => byId(control.dataset.close).close());
}
for (const control of document.querySelectorAll("[data-filter]")) {
  control.addEventListener("click", () => {
    filter = control.dataset.filter;
    for (const other of document.querySelectorAll("[data-filter]")) {
      other.setAttribute("aria-pressed", String(other === control));
    }
    if (latest) render(latest);
  });
}
byId("pause").addEventListener("click", event => perform(event.currentTarget, () => {
  if (!latest) return undefined;
  return action("/api/pause", { value: !latest.paused }, latest.paused ? "调度已恢复。" : "已暂停启动新的续跑回合。");
}));
byId("scan").addEventListener("click", event => perform(event.currentTarget, async () => {
  message("正在扫描本机 Codex 会话…");
  const state = await request("/api/discover", {});
  render(state);
  const count = (state.candidates || []).length;
  message(count ? "发现 " + count + " 个中断会话，可选择授权续跑。" : "未发现因额度或网络中断的会话。");
}));
byId("refresh").addEventListener("click", event => perform(event.currentTarget, async () => {
  const state = await request("/api/refresh", {});
  render(state);
  message(state.quotaError || "已读取订阅额度。", Boolean(state.quotaError));
}));
byId("quota-reserve-form").addEventListener("submit", event => {
  event.preventDefault();
  perform(byId("quota-reserve-save"), () =>
    action("/api/quota-reserve", { value: reserveInput.valueAsNumber }, "已保存续跑额度保留线。"));
});
byId("reset-auto").addEventListener("click", event => perform(event.currentTarget, () => {
  if (!latest?.resetCards) return undefined;
  const value = !latest.resetCards.enabled;
  return action("/api/reset-cards", { value }, value ? "已开启到期前一分钟自动使用。" : "已关闭重置卡自动使用。");
}));
byId("notify").addEventListener("click", event => perform(event.currentTarget, async () => {
  if (window.webkit?.messageHandlers?.testNotification) {
    window.webkit.messageHandlers.testNotification.postMessage("");
    message("正在向 macOS 发送测试。");
  } else {
    await request("/api/notification", {});
    message("已向 macOS 发送测试。");
  }
}));

window.addEventListener("resume-notification", event => {
  if (event.detail === "delivered-to-system") message("macOS 已接收测试通知。");
  else if (event.detail === "denied") message("通知权限未开启。可在「系统设置 → 通知」中允许。", true);
  else message("macOS 暂未接受通知。请检查系统通知设置。", true);
});

byId("locked").hidden = Boolean(token);
byId("dashboard").hidden = !token;
if (token) {
  load();
  setInterval(tick, 1000);
  setInterval(load, 15000);
}
