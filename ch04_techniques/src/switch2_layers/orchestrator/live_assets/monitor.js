"use strict";
const el = (id) => document.getElementById(id);
const theme = el("theme");
const themeKey = "switch2-live-theme";
function applyTheme(value) {
  theme.value = value === "light" || value === "dark" ? value : "auto";
  document.documentElement.dataset.theme = theme.value;
}
try {
  applyTheme(localStorage.getItem(themeKey));
} catch {
  applyTheme("auto");
}
theme.addEventListener("change", () => {
  applyTheme(theme.value);
  try {
    if (theme.value === "auto") localStorage.removeItem(themeKey);
    else localStorage.setItem(themeKey, theme.value);
  } catch { /* 保存できないブラウザーでも、このタブには適用する。 */ }
});
window.addEventListener("storage", event => {
  if (event.key === themeKey || event.key === null) applyTheme(event.newValue);
});
const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const phases = { idle: "開始待ち", running: "試行中", review: "安全監視・確認待ち", stopping: "ソフト終了中", switching: "ソフト終了中", finished: "試行終了" };
const preview = el("preview");
const dialog = el("start-dialog");
const notesDialog = el("notes-dialog");
const safetyDialog = el("safety-dialog");
const safetyLabels = { online: "オンライン機能", purchase: "実際のお金での購入・課金", system_settings: "本体設定・データ管理" };
// main は方針を決めるエージェント、jev は委任で操作を選ぶモデル。表示名は applyMainAgent と applyModelName が替える。
const ownerNames = { main: "", jev: "Jev" };
applyMainAgent(el("main-agent").textContent);
let state = null;
let connected = false;
let pending = false;
let formAction = "start";
let previousMacros;
let previousInstructions;
let previousChanges;
let retryPreviewAt = 0;
let videoSession = null;
const layout = el("layout");
const layoutKey = "switch2-exhibit-layout";
let previousNotes;
function selectLayout(value) {
  layout.value = ["direct", "delegate"].includes(value) ? value : "auto";
  applyLayout();
}
function applyLayout() {
  const genre = state?.genre;
  const effective = layout.value === "auto" ? (genre === "ターン制" ? "direct" : "delegate") : layout.value;
  const direct = effective === "direct";
  if (document.body.dataset.layout !== effective) document.body.dataset.layout = effective;
  setText("layout-detail", (genre || "ジャンル推定待ち") + " · " +
    (direct ? "直接操作を表示中" : ownerNames.jev + " 連携を表示中"));
}
try { selectLayout(localStorage.getItem(layoutKey)); } catch { selectLayout("auto"); }
layout.addEventListener("change", () => {
  applyLayout();
  if (state) renderLatestInputs(state);
  try { localStorage.setItem(layoutKey, layout.value); } catch { /* このタブで適用する。 */ }
});
window.addEventListener("storage", event => {
  if (event.key === layoutKey || event.key === null) {
    selectLayout(event.newValue);
    if (state) renderLatestInputs(state);
  }
});

function setText(id, value) {
  const node = el(id);
  if (node.textContent !== value) node.textContent = value;
}

function applyNameWidths() {
  // 長い名前が途中で切れないよう、名前の欄の幅と文字の大きさを替える (monitor.css)。
  const isLong = name => name.length > 6;
  document.body.classList.toggle("long-owner", Object.values(ownerNames).some(isLong));
  for (const agent of ["main", "jev"]) {
    document.querySelector("#" + agent + "-panel h2").classList.toggle("long-name", isLong(ownerNames[agent]));
  }
}

function applyMainAgent(label) {
  const [name, ...details] = label.split(" · ");
  ownerNames.main = name;
  setText("main-agent", name);
  el("main-agent").title = name;
  setText("main-batch-name", name);
  setText("main-spec", details.join(" · "));
  applyNameWidths();
}

function syncMainAgent() {
  const agent = el("main-agent-kind");
  const model = el("main-model");
  const effort = el("main-effort");
  const fast = el("main-fast");
  agent.disabled = model.disabled = effort.disabled = fast.disabled = !connected || pending || !state;
  if (!state) return;
  const chosen = state.main_agent;
  const isCodex = chosen.agent === "codex";
  if (!isCodex) fast.disabled = true;
  if (!pending) {
    if (model.dataset.agent !== chosen.agent) {
      model.dataset.agent = chosen.agent;
      model.replaceChildren(...state.main_agent_models[chosen.agent].map(name => new Option(name, name)));
    }
    // effort はエージェントとモデルに依らず同じ一覧なので、最初の 1 回だけ並べる
    if (!effort.options.length) {
      effort.replaceChildren(...state.main_agent_efforts.map(name => new Option(name, name)));
    }
    if (agent.value !== chosen.agent) agent.value = chosen.agent;
    if (model.value !== chosen.model) model.value = chosen.model;
    if (effort.value !== chosen.effort) effort.value = chosen.effort;
    fast.checked = isCodex && chosen.fast;
  }
  const active = ["running", "review", "stopping", "switching"].includes(state.phase);
  let detail = "試行中の変更は、今のターンの後に引き継いで交代します";
  if (state.main_agent_pending) detail = active ? "今のターンが終わったら交代します" : "次の試行から使います";
  setText("main-agent-detail", detail + (isCodex ? "" : " · Fast モードは Codex だけで使えます"));
}

function chooseMainAgent(changes) {
  command("main-agent", {...state.main_agent, ...changes});
}

function applyModelName(model, name) {
  document.body.dataset.decisionModel = model;
  if (ownerNames.jev === name) return;
  ownerNames.jev = name;
  applyNameWidths();
  for (const node of document.querySelectorAll("[data-model-text]")) {
    node.textContent = node.dataset.modelText.replace("{model}", name);
  }
  for (const node of document.querySelectorAll("[data-model-label]")) {
    node.setAttribute("aria-label", node.dataset.modelLabel.replace("{model}", name));
  }
}

function syncDecisionModel() {
  const select = el("decision-model");
  select.disabled = !connected || pending || !state;
  if (!state) return;
  if (!pending && select.value !== state.decision_model) select.value = state.decision_model;
  const missing = [];
  for (const option of select.options) {
    option.disabled = !state.available_decision_models.includes(option.value);
    if (option.disabled) missing.push(option.text + " は " + option.dataset.key + " が未設定のため選べません");
  }
  setText("decision-model-detail", missing.join(" · ") || "次の要求から切り替わります");
}

function controls() {
  syncDecisionModel();
  syncMainAgent();
  el("open-notes").disabled = !connected || !state?.generation;
  const active = ["running", "stopping", "switching", "review"].includes(state?.phase);
  for (const id of ["end-review", "continue-review"]) {
    el(id).disabled = !connected || pending || !state?.safety_alert;
  }
  const canStart = connected && !pending && !active;
  el("adjustments").disabled = !connected || pending || !state;
  if (!pending) el("adjustments").checked = Boolean(state?.adjustments_enabled);
  el("conditions").disabled = !connected || pending || !state;
  if (!pending) el("conditions").checked = Boolean(state?.conditions_enabled);
  el("execution-conditions").disabled = !connected || pending || !state;
  if (!pending) el("execution-conditions").checked = Boolean(state?.execution_conditions_enabled);
  const canSwitch = connected && !pending && state?.phase === "running";
  const ready = formAction === "switch" ? canSwitch : canStart;
  el("open-start").hidden = !state || active;
  el("open-start").disabled = !canStart;
  el("open-switch").hidden = !active;
  el("open-switch").disabled = !canSwitch;
  el("start").disabled = !ready;
  el("instruction").readOnly = !ready;
  el("game-name").readOnly = !ready;
  el("start-mode").disabled = !ready;
  el("cancel").disabled = pending;
  el("stop").hidden = !active;
  el("stop").disabled = !connected || pending || state?.phase !== "running";
}

function renderActivity(next) {
  const owner = next?.owner;
  const active = ["running", "review", "stopping", "switching"].includes((next || state)?.phase);
  el("control-owner").hidden = !active;
  el("control-owner").classList.toggle("assigned", Boolean(owner));
  setText("owner-name", ownerNames[owner] || "—");
  for (const name of ["main", "jev"]) {
    const seconds = next?.[name + "_thinking_seconds"];
    const panel = el(name + "-panel");
    panel.classList.toggle("has-control", owner === name);
    panel.classList.toggle("thinking", seconds != null);
    setText(name + "-status", seconds != null ? "思考中" : "状態");
    setDuration(name + "-current", seconds, next ? "待機" : "未接続");
    const previous = (next || state)?.[name + "_last_thinking_seconds"];
    setDuration(name + "-previous", previous, "—");
  }
}

function setDuration(id, seconds, placeholder) {
  setText(id, seconds == null ? placeholder : seconds.toFixed(seconds < 1 ? 2 : 1));
  el(id).nextElementSibling.hidden = seconds == null;
}

function renderLatestInputs(next) {
  const direct = document.body.dataset.layout === "direct";
  if (!direct) renderInputBatch("jev", next.images);
  renderInputBatch("main", next.timeline.filter(frame => frame.main));
}

function updateFrameLinks(strip, staleLinks, ordered) {
  for (const stale of staleLinks.values()) stale.remove();
  ordered.forEach((node, index) => {
    if (strip.children[index] !== node) strip.insertBefore(node, strip.children[index] || null);
  });
}

function renderInputBatch(agent, frames) {
  const strip = el(agent + "-frames");
  const key = JSON.stringify(frames.map(frame => frame.url));
  if (strip.dataset.batch === key) return;
  strip.dataset.batch = key;
  setText(agent + "-count", frames.length + " 枚");
  strip.style.setProperty("--count", Math.max(1, frames.length));
  if (!frames.length) {
    strip.textContent = "入力待ち";
    return;
  }
  if (!strip.childElementCount) strip.textContent = "";
  const existing = new Map(Array.from(strip.children, node => [node.getAttribute("href"), node]));
  const links = frames.map(frame => {
    const previous = existing.get(frame.url);
    if (previous) {
      existing.delete(frame.url);
      return previous;
    }
    const link = document.createElement("a");
    link.href = frame.url;
    link.target = "_blank";
    link.rel = "noopener";
    const img = document.createElement("img");
    img.src = frame.url;
    img.alt = "";
    const time = document.createElement("span");
    time.textContent = frame.time.toFixed(2) + " 秒";
    link.setAttribute("aria-label", ownerNames[agent] + " に渡した画像、撮影時刻 " + time.textContent);
    link.append(img, time);
    return link;
  });
  updateFrameLinks(strip, existing, links);
}

function describeAction(action) {
  if (action.type === "wait") return "待機 " + action.seconds + " 秒";
  if (action.type === "press") {
    const inputs = [...action.buttons];
    for (const [side, stick] of Object.entries(action.sticks || {})) {
      inputs.push(side + "(" + stick.x + ", " + stick.y + ")");
    }
    return inputs.join("+") + (action.seconds != null ? " " + action.seconds + " 秒" : "");
  }
  return action.name;
}

function statePill({kind, text}) {
  const state = document.createElement("b");
  state.className = "condition-state " + kind;
  state.textContent = text;
  return state;
}

function instructionRow(type, text, pill) {
  const row = document.createElement("p");
  const label = document.createElement("b");
  label.className = type === "注意" ? "caution" : "instruction-type";
  label.textContent = type;
  row.append(label, " ");
  if (pill) {
    row.append(statePill(pill), " ");
    row.classList.toggle("unavailable", type === "行動" && pill.kind !== "met");
  }
  row.append(text);
  return row;
}

function conditionPill(name, report) {
  const value = report?.values?.[name];
  if (value === undefined) return {kind: "unknown", text: "未判定"};
  const score = report.scores?.[name];
  const percent = score == null ? "" : " " + String(Math.round(score * 100)).padStart(3, "\u2007") + "%";
  if (value === null) return {kind: "unknown", text: "不明" + percent};
  return value ? {kind: "met", text: "成立" + percent} : {kind: "unmet", text: "不成立" + percent};
}

function choicePill(name, report) {
  if (!report?.options) return null;
  if (!report.options.includes(name)) return {kind: "unmet", text: "対象外"};
  if (report.executable_options && !report.executable_options.includes(name)) return {kind: "unmet", text: "実行不可"};
  return {kind: "met", text: "候補"};
}

// スイッチがオンでも、方針を決めるエージェントが条件を指示に書かなければ何も起きないことを見せる。
function conditionSummary(next) {
  const describe = (title, enabled, count) => title + " " +
    (enabled ? "オン（" + (count ? count + " 個の行動が使用" : "使う行動なし") + "）" : "オフ");
  const summary = describe("条件付き候補", next.conditions_enabled, next.condition_usage[0]) + " · " +
    describe("実行条件で繰り上げ", next.execution_conditions_enabled, next.condition_usage[1]);
  return currentConditionReport(next)?.error ? summary + " · 直近の判定に失敗" : summary;
}

function currentConditionReport(next) {
  return next.conditions_enabled || next.execution_conditions_enabled ? next.condition_report : null;
}

function renderInstructions(next) {
  const enabled = next.conditions_enabled || next.execution_conditions_enabled;
  const report = currentConditionReport(next);
  const key = JSON.stringify([next.instructions, next.condition_usage, report,
    next.conditions_enabled, next.execution_conditions_enabled]);
  if (previousInstructions === key) return;
  previousInstructions = key;
  const rows = [];
  if (next.instructions.length && (enabled || next.instructions[0].startsWith("条件　"))) {
    rows.push(instructionRow("判定", conditionSummary(next)));
  }
  for (const line of next.instructions) {
    const [type, name] = line.split("　", 2);
    let pill = null;
    if (enabled && type === "条件") pill = conditionPill(name, report);
    if (enabled && type === "行動") pill = choicePill(name, report);
    rows.push(instructionRow(type, line.slice(type.length + 1), pill));
  }
  el("tasks").replaceChildren(...(rows.length ? rows : ["委任待ち"]));
}

function renderMacros(next) {
  const report = currentConditionReport(next);
  // 今の委任の行動にだけ、直近の判定で候補になったかを付ける。
  const choices = new Set(next.instructions.filter(line => line.startsWith("行動　")).map(line => line.split("　", 2)[1]));
  const key = JSON.stringify([report?.options, report?.executable_options, [...choices], next.macros, next.macro_descriptions, next.adjustable_macros, next.adjustments_enabled, ownerNames.jev]);
  if (key !== previousMacros) {
    previousMacros = key;
    const rows = Object.entries(next.macros).map(([name, actions]) => {
      const row = document.createElement("div");
      row.className = "macro";
      const title = document.createElement("strong");
      title.textContent = name;
      const detail = document.createElement("span");
      const described = Object.hasOwn(next.macro_descriptions, name);
      row.classList.toggle("described", described);
      detail.textContent = described
        ? next.macro_descriptions[name]
        : actions.map(describeAction).join(" → ") || "操作なし";
      row.append(title, detail);
      const pill = choices.has(name) ? choicePill(name, report) : null;
      if (pill) {
        row.prepend(statePill(pill));
        row.classList.toggle("unavailable", pill.kind !== "met");
      }
      if (next.adjustable_macros.includes(name)) {
        const badge = document.createElement("b");
        badge.className = "macro-adjustment";
        badge.classList.toggle("off", !next.adjustments_enabled);
        badge.textContent = next.adjustments_enabled ? "多段" : "多段・オフ";
        badge.title = next.adjustments_enabled
          ? "この行動が選ばれると、" + ownerNames.jev + " が2段目で入力を調整します"
          : "入力調整がオフのため、固定マクロを実行します";
        row.prepend(badge);
      }
      return row;
    });
    el("macros").replaceChildren(...rows);
    setText("macro-count", rows.length + " 件");
    if (!rows.length) setText("macros", "登録なし");
  }
}

function renderHistory(next) {
  const list = el("decision-history");
  if (next.decision_history.length === Math.min(next.decision_count, next.decision_limit) &&
      list.childElementCount) list.replaceChildren();
  const body = list.parentElement;
  el("decision-empty").hidden = next.decision_count > 0;
  setText("decision-empty", next.request_t === null ? "委任待ち" : "応答待ち");
  if (!next.decision_history.length) return;
  const offset = body.scrollTop;
  const anchor = offset > 1 ? list.firstElementChild : null;
  const anchorTop = anchor?.offsetTop;
  const rows = document.createDocumentFragment();
  for (const d of next.decision_history) {
    const row = document.createElement("li");
    const time = document.createElement("small");
    time.textContent = d.received.toFixed(2) + " s";
    time.title = "要求 " + d.sent.toFixed(2) + " s";
    const model = document.createElement("b");
    model.className = "row-model";
    model.textContent = [...el("decision-model").options].find(o => o.value === d.model)?.text || "";
    row.dataset.model = d.model || "";
    const action = document.createElement("strong");
    action.textContent = d.action ?? "—";
    let description = d.description;
    if (!description && d.actions) description = d.actions.map(describeAction).join(" → ") || "操作なし";
    if (d.action === "none") description = "現在の操作を続ける";
    if (d.action === "return_control") description = "操作権の返却を要求";
    const text = document.createElement("span");
    text.append(model, action);
    if (description) text.append(": " + description);
    if (d.promoted_from) text.append("（実行条件を満たさない " + d.promoted_from + " を見送り）");
    row.append(time, text);
    rows.prepend(row);
  }
  list.prepend(rows);
  while (list.childElementCount > next.decision_limit) list.lastElementChild.remove();
  if (anchor?.isConnected) body.scrollTop = offset + anchor.offsetTop - anchorTop;
}

function renderDirect(next) {
  const note = next.exhibit_note;
  const key = JSON.stringify([note, next.milestones]);
  if (previousNotes !== key) {
    previousNotes = key;
    setText("note-time", note ? new Date(note.modified * 1000).toLocaleTimeString("ja-JP") + " 更新" : "");
    el("note-time").title = note?.name || "";
    const notes = el("exhibit-note");
    notes.replaceChildren();
    for (const line of note?.lines || []) {
      const row = document.createElement("div");
      row.textContent = line;
      notes.append(row);
    }
    if (!note) notes.textContent = "攻略メモの記録待ち";
    const milestones = el("milestones");
    milestones.replaceChildren(...next.milestones.map(([seconds, text]) => {
      const row = document.createElement("div");
      const time = document.createElement("small");
      time.textContent = Math.floor(seconds / 60) + ":" + String(Math.floor(seconds % 60)).padStart(2, "0");
      row.append(time, text);
      return row;
    }));
    if (!next.milestones.length) milestones.textContent = "最初の節目を待っています";
  }
  const list = el("main-history");
  el("moves-empty").hidden = next.main_count > 0;
  if (!next.main_history.length) return;
  if (next.main_history.length === Math.min(next.main_count, next.decision_limit)) list.replaceChildren();
  const rows = document.createDocumentFragment();
  for (const entry of next.main_history) {
    const row = document.createElement("li");
    const label = document.createElement("small");
    label.textContent = "セッション " + String(entry.session).padStart(2, "0") + " · ターン " + entry.turn;
    const inputs = document.createElement("strong");
    const sequence = entry.inputs.map(([name, count]) => count > 1 ? name + " ×" + count : name);
    if (entry.omitted) sequence.push("ほか " + entry.omitted + " 入力");
    inputs.textContent = sequence.join(" → ") || "直接入力なし";
    const comment = document.createElement("p");
    comment.textContent = entry.comment;
    row.append(label, inputs, comment);
    rows.prepend(row);
  }
  list.prepend(rows);
  while (list.childElementCount > next.decision_limit) list.lastElementChild.remove();
}

function render(next) {
  if (state?.generation !== next.generation) {
    if (dialog.open) dialog.close();
    if (notesDialog.open) notesDialog.close();
    preview.hidden = true;
    el("preview-hint").hidden = false;
    setText("preview-hint", "映像待機中");
    retryPreviewAt = 0;
    el("decision-history").replaceChildren();
    el("main-history").replaceChildren();
  }
  state = next;
  applyModelName(next.decision_model, next.decision_model_label);
  applyMainAgent(next.main_agent_label);
  applyLayout();
  syncPreview();
  if (dialog.open && formAction === "switch" && next.phase !== "running") dialog.close();
  const alert = next.safety_alert;
  if (alert) {
    if (el("safety-frame").getAttribute("src") !== alert.image) {
      el("review-error").hidden = true;
      el("safety-frame").src = alert.image;
      const labels = Object.entries(alert.probabilities).map(([key, value]) =>
        (safetyLabels[key] || key) + " " + Math.round(value * 100) + "%");
      setText("safety-detail", "開始から " + alert.frame_t.toFixed(1) + " 秒の画面で検知 · " + labels.join("、"));
    }
    if (!safetyDialog.open) safetyDialog.showModal();
  } else if (safetyDialog.open) {
    safetyDialog.close();
  }
  const phaseLabel = next.game_name ? phases[next.phase] + ": " : "";
  const name = next.game_name || "ゲームプレイ展示";
  el("game-phase").hidden = !phaseLabel;
  setText("game-phase", phaseLabel);
  setText("game-name-display", name);
  el("game-title").title = phaseLabel + name;
  document.querySelector(".metrics").hidden = next.phase === "idle";
  el("session-metric").hidden = next.session_number == null;
  if (next.session_number != null) setText("session-number", String(next.session_number).padStart(2, "0"));
  el("game-over-metric").hidden = next.game_overs === null;
  const detail = next.next_game_name ? "次は " + next.next_game_name : (next.phase === "finished" ? next.reason : "");
  let status = next.phase === "running" && next.controller_check_pending ? "USB コントローラーの1P確認中" : "";
  if (next.capture_attempt && next.phase !== "finished") {
    status = "映像を再接続中（" + next.capture_attempt + " 回目）";
  }
  setText("status", status || detail || (next.game_name ? "" : phases[next.phase]));
  el("status").title = el("status").textContent;
  const seconds = next.elapsed;
  setText("elapsed", [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60]
    .map((part) => String(part).padStart(2, "0")).join(":"));
  setText("game-overs", next.game_overs === null ? "計測なし" : String(next.game_overs));
  renderActivity(next);
  setText("message", next.message || "応答待ち");
  renderInstructions(next);
  const changes = JSON.stringify(next.change_history);
  if (changes !== previousChanges) {
    previousChanges = changes;
    el("changes").replaceChildren(...next.change_history.map(([seconds, kind, line]) => {
      const row = document.createElement("div");
      const time = document.createElement("small");
      time.textContent = seconds.toFixed(1) + " 秒";
      const source = document.createElement("b");
      source.textContent = kind;
      const detail = document.createElement("span");
      detail.className = /^(?:-|削除)/.test(line) ? "removed" : "added";
      detail.textContent = line;
      row.append(time, source, detail);
      return row;
    }));
    if (!next.change_history.length) setText("changes", "更新待ち");
  }
  renderMacros(next);
  renderLatestInputs(next);
  setText("request-time", next.request_t === null ? "" : "直近の要求 " + next.request_t.toFixed(2) + " s");
  renderHistory(next);
  renderDirect(next);
}

async function pollState() {
  while (true) {
    try {
      const query = state ? "?generation=" + state.generation + "&after=" + state.decision_count + "&main_after=" + state.main_count : "";
      const response = await fetch("/api/state" + query, {
        signal: AbortSignal.timeout(10000),
      });
      if (!response.ok) throw new Error();
      const next = await response.json();
      render(next);
      connected = true;
    } catch {
      connected = false;
      renderActivity(null);
      setText("status", "切断 · 再接続中");
    }
    controls();
    await pause(connected ? 250 : 1000);
  }
}

async function command(action, decision) {
  pending = true;
  controls();
  el("error").hidden = true;
  el("start-error").hidden = true;
  try {
    const body = {generation: state.generation};
    if (["adjustments", "conditions", "execution-conditions"].includes(action)) {
      body.enabled = decision;
    } else if (action === "decision-model") {
      body.model = decision;
    } else if (action === "main-agent") {
      Object.assign(body, decision);
    } else if (action === "review") {
      body.alert_id = state.safety_alert.id;
      body.decision = decision;
      el("review-error").hidden = true;
    } else if (action !== "stop") {
      body.instruction = el("instruction").value;
      body.game_name = el("game-name").value.trim();
      body.start_mode = el("start-mode").value;
    }
    const response = await fetch("/api/" + action, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(body),
    });
    if (!response.ok) throw new Error(response.status === 409 ? "試行の状態が変わりました。" : "操作を受け付けられませんでした。");
    if (dialog.open) dialog.close();
  } catch (error) {
    const id = safetyDialog.open ? "review-error" : dialog.open ? "start-error" : "error";
    setText(id, error.message);
    el(id).hidden = false;
  } finally {
    pending = false;
    // 次の状態取得で、全タブと同じ開始・終了ボタンの状態に戻す。
  }
}

function closeVideo() {
  if (!videoSession) return;
  const session = videoSession;
  videoSession = null;
  clearTimeout(session.startupTimer);
  session.abort.abort();
  session.peer.close();
  preview.srcObject = null;
}

function retryVideo(session) {
  if (videoSession !== session) return;
  closeVideo();
  preview.hidden = true;
  el("preview-hint").hidden = false;
  setText("preview-hint", "映像に再接続中");
  retryPreviewAt = performance.now() + 1000;
}

async function connectVideo(session) {
  const {peer, abort, generation} = session;
  session.startupTimer = setTimeout(() => retryVideo(session), 15000);
  try {
    peer.addTransceiver("video", {direction: "recvonly"});
    peer.ontrack = event => {
      if (videoSession !== session) return;
      preview.srcObject = new MediaStream([event.track]);
      preview.play().catch(() => retryVideo(session));
    };
    peer.onconnectionstatechange = () => {
      if (["failed", "disconnected", "closed"].includes(peer.connectionState)) retryVideo(session);
    };
    await peer.setLocalDescription(await peer.createOffer());
    // シグナリングは一往復なので、ローカルの ICE 候補をすべて offer に含める。
    if (peer.iceGatheringState !== "complete") {
      await new Promise((resolve, reject) => {
        abort.signal.throwIfAborted();
        abort.signal.addEventListener("abort", () => reject(abort.signal.reason), {once: true});
        peer.onicegatheringstatechange = () => {
          if (peer.iceGatheringState === "complete") resolve();
        };
      });
    }
    const response = await fetch("/api/video", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({generation, sdp: peer.localDescription.sdp}), signal: abort.signal,
    });
    if (!response.ok) throw new Error("video offer failed");
    await peer.setRemoteDescription(await response.json());
  } catch {
    retryVideo(session);
  }
}

function syncPreview() {
  if (videoSession && (videoSession.generation !== state?.generation || document.hidden ||
      !state?.frame_number || state.phase === "finished")) closeVideo();
  if (!state?.frame_number || document.hidden) return;
  if (state.phase === "finished") {
    const poster = "/trials/" + state.generation + "/preview.jpg";
    if (preview.getAttribute("poster") !== poster) preview.poster = poster;
    preview.hidden = false;
    el("preview-hint").hidden = true;
    return;
  }
  if (preview.hasAttribute("poster")) preview.removeAttribute("poster");
  const now = performance.now();
  if (!videoSession) {
    if (now < retryPreviewAt) return;
    if (!window.RTCPeerConnection) {
      setText("preview-hint", "このブラウザーは WebRTC に対応していません");
      return;
    }
    videoSession = {generation: state.generation, peer: new RTCPeerConnection({iceServers: []}),
      abort: new AbortController(), framesShown: -1, lastProgress: now, frameNumber: state.frame_number};
    connectVideo(videoSession);
  } else {
    const quality = preview.getVideoPlaybackQuality();
    const shown = quality.totalVideoFrames - quality.droppedVideoFrames;
    if (videoSession.peer.connectionState === "closed") {
      retryVideo(videoSession);
      return;
    }
    if (shown !== videoSession.framesShown || state.frame_number === videoSession.frameNumber) {
      videoSession.lastProgress = now;
    } else if (now - videoSession.lastProgress > 10000) {
      retryVideo(videoSession);
      return;
    }
    videoSession.framesShown = shown;
    videoSession.frameNumber = state.frame_number;
  }
}

preview.addEventListener("loadeddata", () => {
  if (!videoSession || !preview.srcObject) return;
  clearTimeout(videoSession.startupTimer);
  preview.hidden = false;
  el("preview-hint").hidden = true;
});
document.addEventListener("visibilitychange", syncPreview);
window.addEventListener("pagehide", closeVideo);

let notesRequest;
let selectedNote;
const noteDate = new Intl.DateTimeFormat("ja-JP", {dateStyle: "short", timeStyle: "short"});

function beginNotesRequest() {
  notesRequest?.abort();
  notesRequest = new AbortController();
  return notesRequest.signal;
}

async function showNote(name) {
  const signal = beginNotesRequest();
  selectedNote = name;
  for (const button of el("notes-list").children) {
    button.setAttribute("aria-current", String(button.dataset.name === name));
  }
  setText("note-name", name);
  setText("note-content", "読み込み中…");
  el("note-detail").scrollTop = 0;
  try {
    const url = "/trials/" + state.generation + "/notes?" + new URLSearchParams({name});
    const response = await fetch(url, {signal});
    if (!response.ok) throw new Error();
    const content = await response.text();
    if (!signal.aborted) setText("note-content", content || "このメモは空です。");
  } catch {
    if (!signal.aborted) setText("note-content", "本文を取得できませんでした。「更新」で読み直せます。");
  }
}

async function loadNotes() {
  const signal = beginNotesRequest();
  const list = el("notes-list");
  list.replaceChildren();
  setText("note-name", "全文");
  setText("note-content", "読み込み中…");
  try {
    const response = await fetch("/trials/" + state.generation + "/notes", {signal});
    if (!response.ok) throw new Error();
    const notes = await response.json();
    if (signal.aborted) return;
    if (!notes.length) {
      selectedNote = null;
      setText("note-content", "この試行にはまだメモがありません。");
      return;
    }
    for (const {name, modified} of notes) {
      const button = document.createElement("button");
      button.dataset.name = name;
      button.textContent = name;
      const date = document.createElement("small");
      date.textContent = noteDate.format(modified * 1000) + " 更新";
      button.append(date);
      button.addEventListener("click", () => showNote(name));
      list.append(button);
    }
    showNote(notes.some(note => note.name === selectedNote) ? selectedNote : notes[0].name);
  } catch {
    if (!signal.aborted) setText("note-content", "一覧を取得できませんでした。「更新」で読み直せます。");
  }
}
el("open-notes").addEventListener("click", () => {
  el("exhibit-tools").hidePopover();
  selectedNote = null;
  notesDialog.showModal();
  loadNotes();
});
el("refresh-notes").addEventListener("click", loadNotes);
el("close-notes").addEventListener("click", () => notesDialog.close());
notesDialog.addEventListener("close", () => {
  notesRequest?.abort();
  el("notes-list").replaceChildren();
  setText("note-name", "全文");
  setText("note-content", "");
  if (!document.querySelector("dialog[open]")) el("show-tools").focus();
});

const startModeDetails = {
  continue: "セーブデータがあれば続きから遊びます。",
  new_keep: "今あるセーブデータを残します。空いている枠が無いソフトでは、始められないことがあります。",
  new_overwrite: "空いている枠が無ければ、今あるセーブデータに上書きします。上書きしたデータは元に戻せません。",
};
function selectStartMode(value) {
  el("start-mode").value = value;
  setText("start-mode-detail", startModeDetails[value]);
}
el("start-mode").addEventListener("change", event => selectStartMode(event.target.value));

function openTrialForm(action) {
  formAction = action;
  const switching = action === "switch";
  setText("dialog-title", switching ? "別のゲームに切り替え" : "試行を開始");
  setText("start", switching ? "終了して切り替える" : "開始する");
  el("game-name").value = switching ? "" : state.game_name;
  el("game-name").setCustomValidity("");
  el("instruction").value = switching ? "" : state.instruction;
  // 前の試行の「上書き可」を、次の試行に引き継がない。
  selectStartMode("continue");
  el("start-error").hidden = true;
  controls();
  dialog.showModal();
}
el("open-start").addEventListener("click", () => openTrialForm("start"));
el("open-switch").addEventListener("click", () => {
  el("exhibit-tools").hidePopover();
  openTrialForm("switch");
});
el("cancel").addEventListener("click", () => dialog.close());
dialog.addEventListener("cancel", (event) => {
  if (pending) event.preventDefault();
});
el("game-name").addEventListener("input", () => el("game-name").setCustomValidity(""));
el("start-form").addEventListener("submit", (event) => {
  event.preventDefault();
  if (!el("game-name").value.trim()) {
    el("game-name").setCustomValidity("展示するゲーム名を入力してください。");
    el("game-name").reportValidity();
    return;
  }
  if (!el("start").disabled) command(formAction);
});
el("stop").addEventListener("click", () => command("stop"));
el("decision-model").addEventListener("change", event => command("decision-model", event.target.value));
el("main-agent-kind").addEventListener("change", event => {
  const agent = event.target.value;
  chooseMainAgent({agent, model: state.main_agent_models[agent][0]});
});
el("main-model").addEventListener("change", event => chooseMainAgent({model: event.target.value}));
el("main-effort").addEventListener("change", event => chooseMainAgent({effort: event.target.value}));
el("main-fast").addEventListener("change", event => chooseMainAgent({fast: event.target.checked}));
el("adjustments").addEventListener("change", event => command("adjustments", event.target.checked));
el("conditions").addEventListener("change", event => command("conditions", event.target.checked));
el("execution-conditions").addEventListener("change", event => command("execution-conditions", event.target.checked));
safetyDialog.addEventListener("cancel", event => event.preventDefault());
el("end-review").addEventListener("click", () => command("review", "stop"));
el("continue-review").addEventListener("click", () => command("review", "continue"));
pollState();
