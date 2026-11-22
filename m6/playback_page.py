"""The Hub's same-origin control page for the RV1106 player."""

PLAYBACK_PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>GsyTrace 小屏回放</title>
<style>
  :root { color-scheme: light; font-family: Inter, "PingFang SC", "Microsoft YaHei", sans-serif;
    line-height: 1.55; background: #f1f5f2; color: #152b23; }
  * { box-sizing: border-box; }
  body { margin: 0; }
  main { max-width: 760px; margin: 0 auto; padding: 40px 20px; }
  h1 { margin: 0 0 20px; font-size: clamp(1.6rem, 5vw, 2.3rem); letter-spacing: -.02em; }
  form { padding: clamp(18px, 4vw, 30px); border: 1px solid #cad8cf; border-radius: 12px; background: white; }
  fieldset { margin: 0; padding: 0; border: 0; min-inline-size: 0; }
  label, legend { font-weight: 650; }
  select { display: block; width: 100%; min-height: 44px; margin: 8px 0 0; padding: 8px 10px;
    color: inherit; background: #f6f9f7; border: 1px solid #9caf9f; border-radius: 7px; font: inherit; }
  .session-info { margin: 8px 0 20px; color: #486256; overflow-wrap: anywhere; }
  .range-group { padding-top: 20px; border-top: 1px solid #dce5de; }
  .range-label, .actions { display: flex; justify-content: space-between; align-items: center;
    flex-wrap: wrap; gap: 4px 16px; }
  output { color: #164e3a; font-variant-numeric: tabular-nums; }
  input[type=range] { display: block; width: 100%; height: 40px; margin: 0 0 9px; accent-color: #14684d; }
  .duration { margin: 3px 0 16px; color: #486256; }
  button { min-height: 44px; padding: 0 18px; border: 1px solid transparent; border-radius: 7px;
    background: #14684d; color: white; font: inherit; font-weight: 650; cursor: pointer; }
  button:hover:not(:disabled) { background: #0d543d; }
  button:disabled { background: #687e72; cursor: default; }
  :focus-visible { outline: 3px solid #14684d; outline-offset: 3px; }
  #feedback { margin: 0; color: #2c674d; }
  #feedback[data-error] { color: #942e28; }
  #active { margin: 16px 0 0; overflow-wrap: anywhere; color: #486256; }
  @media(max-width: 450px) { main { padding: 24px 14px; } .actions button { width: 100%; } .actions { gap: 9px; } }
</style>
</head>
<body>
<main>
<h1>GsyTrace 小屏回放</h1>
<form id="playback-form">
  <fieldset id="controls" disabled>
    <label for="session">录制会话</label>
    <select id="session" name="session_id" aria-describedby="session-info"></select>
    <p class="session-info" id="session-info"></p>
    <section class="range-group" aria-label="播放范围">
      <div class="range-label">
        <label for="start">开始时间</label>
        <output id="start-time" for="start"></output>
      </div>
      <input id="start" name="start_ms" type="range" min="0" step="100"
        aria-describedby="duration">
      <div class="range-label">
        <label for="end">结束时间</label>
        <output id="end-time" for="end"></output>
      </div>
      <input id="end" name="end_ms" type="range" step="100" aria-describedby="duration">
      <p class="duration" id="duration"></p>
    </section>
  </fieldset>
  <div class="actions">
    <button id="submit" type="submit" disabled>发送到小屏</button>
    <p id="feedback" role="status" aria-live="polite">正在读取录制会话…</p>
  </div>
  <p id="active"></p>
</form>
</main>
<script>
"use strict";

const form = document.getElementById("playback-form");
const controls = document.getElementById("controls");
const session = document.getElementById("session");
const sessionInfo = document.getElementById("session-info");
const start = document.getElementById("start");
const end = document.getElementById("end");
const startTime = document.getElementById("start-time");
const endTime = document.getElementById("end-time");
const duration = document.getElementById("duration");
const submit = document.getElementById("submit");
const feedback = document.getElementById("feedback");
const active = document.getElementById("active");
const recordings = new Map();

function clock(ms) {
  const tenths = Math.floor(ms / 100);
  const seconds = Math.floor(tenths / 10);
  const minutes = String(Math.floor(seconds / 60)).padStart(2, "0");
  return minutes + ":" + String(seconds % 60).padStart(2, "0") + "." + tenths % 10;
}

function message(text, isError = false) {
  feedback.toggleAttribute("data-error", isError);
  feedback.textContent = text;
}

function showActive(selection) {
  active.textContent = selection
    ? "已发送 " + selection.session_id + " · " + clock(selection.start_ms)
      + " 至 " + clock(selection.end_ms)
    : "";
}

function updateLabels() {
  const begin = Number(start.value);
  const finish = Number(end.value);
  startTime.textContent = clock(begin);
  endTime.textContent = clock(finish);
  start.setAttribute("aria-valuetext", clock(begin));
  end.setAttribute("aria-valuetext", clock(finish));
  duration.textContent = "片段时长 " + (finish - begin) / 1000 + " 秒，可选 1–30 秒";
}

function updateEnd(preferred) {
  const begin = Number(start.value);
  const min = begin + 1000;
  const max = Math.min(begin + 30000, recordings.get(session.value).last);
  end.min = min;
  end.max = max;
  end.value = Math.max(min, Math.min(max, preferred));
  updateLabels();
}

function loadSelection(selection) {
  const { total, first, last } = recordings.get(session.value);
  sessionInfo.textContent = "总时长 " + clock(total) + " · 可播 " + clock(first) + " 至 " + clock(last);
  start.min = first;
  start.max = last - 1000;
  start.value = selection ? selection.start_ms : first;
  updateEnd(selection ? selection.end_ms : first + 8000);
}

async function api(path, config) {
  const response = await fetch(path, { cache: "no-store", mode: "same-origin", ...config });
  const body = await response.json().catch(() => null);
  if (!response.ok || !body) {
    throw new Error(body && body.error ? body.error : "Hub 请求失败（HTTP " + response.status + "）");
  }
  return body;
}

session.addEventListener("change", () => {
  loadSelection(null);
  message("");
});
start.addEventListener("input", () => {
  updateEnd(Number(end.value));
  message("");
});
end.addEventListener("input", () => {
  updateLabels();
  message("");
});
form.addEventListener("submit", async event => {
  event.preventDefault();
  if (submit.disabled || !recordings.has(session.value)) return;
  const request = {
    session_id: session.value,
    start_ms: Number(start.value),
    end_ms: Number(end.value)
  };
  controls.disabled = true;
  submit.disabled = true;
  message("正在发送…");
  try {
    const { selected } = await api("/api/selection", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(request)
    });
    showActive(selected);
    message("已选中片段。请在小屏点 Play。");
  } catch (error) {
    message(error.message, true);
  } finally {
    controls.disabled = false;
    submit.disabled = false;
  }
});

async function init() {
  try {
    const { sessions, selected } = await api("/api/sessions");
    showActive(selected);
    for (const entry of sessions) {
      if (!Number.isSafeInteger(entry.duration_ms) || entry.duration_ms < 1000) continue;
      const total = entry.duration_ms;
      const first = Math.max(0, Math.ceil((entry.start_ms ?? 0) / 100) * 100);
      const last = Math.floor(Math.min(total, entry.end_ms ?? total) / 100) * 100;
      if (last - first < 1000) continue;
      recordings.set(entry.session_id, { total, first, last });
      const option = document.createElement("option");
      option.value = entry.session_id;
      option.textContent = entry.session_id + " · " + clock(total);
      session.appendChild(option);
    }
    if (recordings.size === 0) {
      message("暂无可播放的录制会话。录制同步后请刷新。");
      return;
    }
    const saved = selected && recordings.has(selected.session_id) ? selected : null;
    session.value = saved ? saved.session_id : recordings.keys().next().value;
    loadSelection(saved);
    controls.disabled = false;
    submit.disabled = false;
    message("");
  } catch (error) {
    message(error.message, true);
  }
}

init();
</script>
</body>
</html>
"""
