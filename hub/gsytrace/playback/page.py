"""The Hub's same-origin controls for playback and single-frame inference."""

PLAYBACK_PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>GsyTrace Playback and Captions</title>
<style>
  :root { color-scheme: light; font-family: Inter, system-ui, sans-serif;
    line-height: 1.55; background: #f1f5f2; color: #152b23; }
  * { box-sizing: border-box; }
  body { margin: 0; }
  main { max-width: 760px; margin: 0 auto; padding: 40px 20px; }
  h1 { margin: 0 0 20px; font-size: clamp(1.6rem, 5vw, 2.3rem); letter-spacing: -.02em; }
  .panel { padding: clamp(18px, 4vw, 30px); border: 1px solid #cad8cf; border-radius: 12px; background: white; }
  .panel + .panel { margin-top: 16px; }
  h2 { margin: 0 0 14px; font-size: 1.25rem; }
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
  [role=status] { margin: 0; color: #2c674d; }
  [role=status][data-error] { color: #942e28; }
  #active { margin: 16px 0 0; overflow-wrap: anywhere; color: #486256; }
  .frame-actions { justify-content: flex-start; }
  #frame-feedback { margin-top: 10px; }
  .frame-image { display: block; width: 100%; max-height: 420px; object-fit: contain;
    background: #14241d; border-radius: 7px; }
  #frame-result { margin-top: 16px; }
  .frame-details { display: grid; grid-template-columns: max-content minmax(0, 1fr);
    gap: 5px 14px; margin: 12px 0; font-size: .92rem; }
  .frame-details dt { color: #486256; }
  .frame-details dd { margin: 0; overflow-wrap: anywhere; font-variant-numeric: tabular-nums; }
  .caption-result { border-top: 1px solid #dce5de; padding-top: 12px; }
  .caption-result p { margin: 0 0 8px; overflow-wrap: anywhere; white-space: pre-wrap; }
  .caption-result small { color: #486256; }
  @media(max-width: 450px) { main { padding: 24px 14px; } .actions button { width: 100%; } .actions { gap: 9px; } }
</style>
</head>
<body>
<main>
<h1>GsyTrace Playback and Captions</h1>
<form id="playback-form" class="panel" aria-labelledby="playback-title">
  <fieldset id="controls" disabled>
    <label for="session">Recording session</label>
    <select id="session" name="session_id" aria-describedby="session-info"></select>
    <p class="session-info" id="session-info"></p>
    <section class="range-group" aria-label="Playback range">
      <h2 id="playback-title">Playback on the device</h2>
      <div class="range-label">
        <label for="start">Start time</label>
        <output id="start-time" for="start"></output>
      </div>
      <input id="start" name="start_ms" type="range" min="0" step="100"
        aria-describedby="duration">
      <div class="range-label">
        <label for="end">End time</label>
        <output id="end-time" for="end"></output>
      </div>
      <input id="end" name="end_ms" type="range" step="100" aria-describedby="duration">
      <p class="duration" id="duration"></p>
    </section>
  </fieldset>
  <div class="actions">
    <button id="submit" type="submit" disabled>Send to device</button>
    <p id="feedback" role="status" aria-live="polite">Loading recordings…</p>
  </div>
  <p id="active"></p>
</form>
<section class="panel" aria-labelledby="frame-title">
  <h2 id="frame-title">Single-frame captioning</h2>
  <fieldset id="frame-controls" disabled>
    <div class="range-label">
      <label for="frame-seek">Frame time</label>
      <output id="frame-time" for="frame-seek"></output>
    </div>
    <input id="frame-seek" type="range" step="1" aria-describedby="session-info">
    <div class="actions frame-actions">
      <button id="frame-preview" type="button">Preview frame</button>
      <button id="frame-infer" type="button" disabled>Generate caption</button>
    </div>
  </fieldset>
  <p id="frame-feedback" role="status" aria-live="polite"></p>
  <div id="frame-result" hidden>
    <img class="frame-image" id="frame-image" alt="Original video frame at the selected time">
    <dl class="frame-details">
      <dt>Selected time</dt><dd id="frame-requested"></dd>
      <dt>Actual frame time</dt><dd id="frame-source"></dd>
      <dt>Source segment</dt><dd id="frame-segment"></dd>
    </dl>
    <div id="frame-caption-result" class="caption-result" hidden>
      <strong>Model caption</strong>
      <p id="frame-caption"></p>
      <small id="frame-elapsed"></small>
    </div>
  </div>
</section>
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
const frameControls = document.getElementById("frame-controls");
const frameSeek = document.getElementById("frame-seek");
const frameTime = document.getElementById("frame-time");
const previewButton = document.getElementById("frame-preview");
const inferButton = document.getElementById("frame-infer");
const frameFeedback = document.getElementById("frame-feedback");
const frameResult = document.getElementById("frame-result");
const frameImage = document.getElementById("frame-image");
const frameRequested = document.getElementById("frame-requested");
const frameSource = document.getElementById("frame-source");
const frameSegment = document.getElementById("frame-segment");
const frameCaptionResult = document.getElementById("frame-caption-result");
const frameCaption = document.getElementById("frame-caption");
const frameElapsed = document.getElementById("frame-elapsed");
let frameRevision = 0;
let currentFrame = null;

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

function frameClock(us, precision = 6) {
  const seconds = Math.floor(us / 1000000);
  const minutes = String(Math.floor(seconds / 60)).padStart(2, "0");
  const fraction = String(us % 1000000).padStart(6, "0").slice(0, precision);
  return minutes + ":" + String(seconds % 60).padStart(2, "0") + "." + fraction;
}

function frameMessage(text, isError = false) {
  frameFeedback.toggleAttribute("data-error", isError);
  frameFeedback.textContent = text;
}

function resetFrame() {
  frameRevision += 1;
  currentFrame = null;
  frameResult.hidden = true;
  frameCaptionResult.hidden = true;
  frameImage.removeAttribute("src");
  previewButton.disabled = false;
  inferButton.disabled = true;
  frameMessage("");
}

function updateFrameTime() {
  const label = frameClock(Number(frameSeek.value) * 1000, 3);
  frameTime.textContent = label;
  frameSeek.setAttribute("aria-valuetext", label);
}

function useFrameRecording() {
  const { frameFirst, frameLast } = recordings.get(session.value);
  resetFrame();
  frameSeek.min = frameFirst;
  frameSeek.max = frameLast;
  frameSeek.value = Math.max(frameFirst, Math.min(frameLast, Number(start.value)));
  updateFrameTime();
  frameControls.disabled = false;
}

function showActive(selection) {
  active.textContent = selection
    ? "Sent " + selection.session_id + " · " + clock(selection.start_ms)
      + " to " + clock(selection.end_ms)
    : "";
}

function updateLabels() {
  const begin = Number(start.value);
  const finish = Number(end.value);
  startTime.textContent = clock(begin);
  endTime.textContent = clock(finish);
  start.setAttribute("aria-valuetext", clock(begin));
  end.setAttribute("aria-valuetext", clock(finish));
  duration.textContent = "Clip duration: " + (finish - begin) / 1000 + " s (choose 1–30 s)";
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
  sessionInfo.textContent = "Duration: " + clock(total) + " · Available range: " + clock(first) + " to " + clock(last);
  start.min = first;
  start.max = last - 1000;
  start.value = selection ? selection.start_ms : first;
  updateEnd(selection ? selection.end_ms : first + 8000);
}

async function api(path, config) {
  const response = await fetch(path, { cache: "no-store", mode: "same-origin", ...config })
    .catch(() => { throw new Error("Cannot connect to the Hub. Try again."); });
  const body = await response.json().catch(() => null);
  if (!response.ok || !body) {
    throw new Error(body && body.error ? body.error : "Hub request failed (HTTP " + response.status + ")");
  }
  return body;
}

function post(path, body) {
  return api(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body)
  });
}

frameSeek.addEventListener("input", () => {
  resetFrame();
  updateFrameTime();
});

previewButton.addEventListener("click", async () => {
  if (previewButton.disabled || !recordings.has(session.value)) return;
  resetFrame();
  const revision = frameRevision;
  const request = { session_id: session.value, time_ms: Number(frameSeek.value) };
  previewButton.disabled = true;
  frameMessage("Extracting the frame from the recording…");
  try {
    const { frame_id, image_base64, frame } = await post("/api/frame/preview", request);
    if (revision !== frameRevision) return;
    if (!frame_id || typeof image_base64 !== "string" || !frame
        || frame.session_id !== request.session_id || frame.requested_ms !== request.time_ms) {
      throw new Error("The Hub returned a different frame. Preview it again.");
    }
    currentFrame = { id: frame_id, source: frame };
    frameImage.src = "data:image/png;base64," + image_base64;
    frameRequested.textContent = frameClock(frame.requested_ms * 1000, 3);
    frameSource.textContent = frameClock(frame.source_us);
    frameSegment.textContent = frame.segment_file + " · At " + frameClock(frame.segment_us);
    frameResult.hidden = false;
    inferButton.disabled = false;
    frameMessage("Frame ready for captioning.");
  } catch (error) {
    if (revision === frameRevision) frameMessage(error.message, true);
  } finally {
    if (revision === frameRevision) previewButton.disabled = false;
  }
});

inferButton.addEventListener("click", async () => {
  if (inferButton.disabled || !currentFrame) return;
  const revision = frameRevision;
  const captured = currentFrame;
  previewButton.disabled = true;
  inferButton.disabled = true;
  frameCaptionResult.hidden = true;
  frameMessage("Generating the caption…");
  try {
    const { frame, caption, elapsed_ms } = await post("/api/frame/infer", { frame_id: captured.id });
    if (revision !== frameRevision) return;
    const sourceFields = ["session_id", "requested_ms", "source_us", "segment_file", "segment_us", "frame_sha256"];
    if (!frame || !sourceFields.every(field => frame[field] === captured.source[field])
        || typeof caption !== "string" || !caption.trim()) {
      throw new Error("The caption does not match the previewed frame. Generate it again.");
    }
    frameCaption.textContent = caption;
    frameElapsed.textContent = Number.isFinite(elapsed_ms) ? "Inference time: " + (elapsed_ms / 1000).toFixed(2) + " s" : "";
    frameCaptionResult.hidden = false;
    frameMessage("Caption ready.");
  } catch (error) {
    if (revision === frameRevision) frameMessage(error.message, true);
  } finally {
    if (revision === frameRevision) {
      previewButton.disabled = false;
      inferButton.disabled = false;
    }
  }
});

session.addEventListener("change", () => {
  loadSelection(null);
  useFrameRecording();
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
  message("Sending…");
  try {
    const { selected } = await post("/api/selection", request);
    showActive(selected);
    message("Clip selected. Tap Play on the device.");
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
    for (const [index, entry] of sessions.entries()) {
      if (!Number.isSafeInteger(entry.duration_ms) || entry.duration_ms < 1000) continue;
      const total = entry.duration_ms;
      const frameFirst = Math.max(0, Math.ceil(entry.start_ms ?? 0));
      const exclusiveEnd = Math.min(total, entry.end_ms ?? total);
      const frameLast = Math.ceil(exclusiveEnd) - 1;
      const first = Math.ceil(frameFirst / 100) * 100;
      const last = Math.floor(exclusiveEnd / 100) * 100;
      if (last - first < 1000) continue;
      recordings.set(entry.session_id, { total, first, last, frameFirst, frameLast });
      const option = document.createElement("option");
      option.value = entry.session_id;
      option.textContent = "Recording " + (sessions.length - index) + " · " + clock(total)
        + " · " + entry.session_id.slice(0, 8);
      session.appendChild(option);
    }
    if (recordings.size === 0) {
      message("No recordings are ready to play. Refresh after the recording syncs.");
      return;
    }
    const saved = selected && recordings.has(selected.session_id) ? selected : null;
    session.value = saved ? saved.session_id : recordings.keys().next().value;
    loadSelection(saved);
    useFrameRecording();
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
