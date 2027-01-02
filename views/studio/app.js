"use strict";
const bridge = window.AstrBotPluginPage;
const $ = (id) => document.getElementById(id);
const all = (s) => Array.from(document.querySelectorAll(s));
const esc = (s) =>
  String(s ?? "").replace(
    /[&<>"']/g,
    (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[
        c
      ],
  );
const time = (n) =>
  new Date(n * 1000).toLocaleString("zh-CN", { hour12: false });
const duration = (j) => (j.finished - j.created).toFixed(1) + " 秒";
const labels = {
  text: "画图",
  bot: "Bot 自拍",
  edit: "图片编辑",
  studio: "工作台",
  tool: "对话工具",
  command: "聊天指令",
  queued: "排队中",
  running: "正在绘制",
  done: "已完成",
  failed: "失败",
  partial: "部分完成",
  interrupted: "已中断",
};
const icons = {
  spark: "M10 3Q10 12 2 13Q10 14 10 22Q11 14 19 13Q11 12 10 3ZM19 2v6m-3-3h6",
  grid: "M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z",
  user: "M16 8a4 4 0 1 1-8 0 4 4 0 1 1 8 0M4 21a8 7 0 0 1 16 0",
  tune: "M3 7h8m4 0h6M3 17h3m4 0h11M15 7a2 2 0 1 1-4 0 2 2 0 0 1 4 0M10 17a2 2 0 1 1-4 0 2 2 0 1 1 4 0",
  clock: "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M12 7v5l3 2",
  heart: "M12 21 3.7 12C-1 6 7 0 12 6c5-6 13 0 8.3 6Z",
  plus: "M12 4v16M4 12h16",
  down: "M12 3v12m-5-5 5 5 5-5M4 16v5h16v-5",
};
const icon = (k) =>
  `<svg viewBox="0 0 24 24" aria-hidden="true" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" fill="none"><path d="${icons[k]}"/></svg>`;
all("[data-icon]").forEach((el) => (el.innerHTML = icon(el.dataset.icon)));
const get = (route, params = {}) => bridge.apiGet(route, params);
const post = (route, body) => bridge.apiPost(route, body);
const defaultHint = $("prompt").placeholder;
let config = { providers: [], refs: [] },
  mode = "text",
  size = "1024x1024",
  ref = "",
  materials = [],
  uploading = false,
  oldIdentity = "",
  tab = "make",
  selected = "",
  savedCount = 0;
let editProvider = "",
  focusedJob = "",
  favoriteOnly = false,
  offset = 0,
  searchSeq = 0;
let lastJobs = null,
  toastTimer,
  debounce;
const thumbs = new Map();
function toast(message) {
  const el = $("notice");
  el.textContent = message;
  if (!el.matches(":popover-open")) el.showPopover();
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.hidePopover(), 4000);
}
function report(error) {
  toast(error.message || "操作失败，请稍后重试。");
}
window.addEventListener("unhandledrejection", (e) => {
  e.preventDefault();
  report(e.reason);
});
async function busy(button, fn) {
  if (button.disabled) return;
  button.disabled = true;
  try {
    await fn();
  } finally {
    button.disabled = false;
  }
}
function img(id, alt = "作品缩略图") {
  return `<img data-img="${esc(id)}" alt="${alt}">`;
}
async function hydrate(root) {
  const pending = [...root.querySelectorAll("img[data-img]")];
  async function load() {
    while (pending.length) {
      const el = pending.shift(),
        id = el.dataset.img;
      if (!el.isConnected) continue;
      try {
        if (!thumbs.has(id)) {
          if (thumbs.size > 80) thumbs.delete(thumbs.keys().next().value);
          thumbs.set(
            id,
            get("preview", { id }).then((r) => r.src),
          );
        }
        const src = await thumbs.get(id);
        if (el.dataset.img === id) {
          el.src = src;
          el.removeAttribute("data-img");
        }
      } catch {
        thumbs.delete(id);
        el.alt = "预览加载失败";
      }
    }
  }
  await Promise.all(Array.from({ length: 4 }, load));
}
function tabTo(next) {
  tab = next;
  all("main>section").forEach((el) => (el.hidden = el.id !== next));
  all("nav [data-tab]").forEach((el) =>
    el.classList.toggle("active", el.dataset.tab === next),
  );
  if (next === "gallery") gallery();
  if (next === "bot" || next === "connect") settings();
  window.scrollTo(0, 0);
}
function materialLimit() {
  return mode === "text" ? 16 : 15;
}
function renderMaterials() {
  const offset = mode === "text" ? 1 : 2;
  $("materialTitle").textContent = offset === 1 ? "参考图" : "辅助参考图";
  $("materialHelp").textContent = materials.length
    ? `已选 ${materials.length} / ${materialLimit()} 张。请在描述中按图号说明各图用途。`
    : offset === 1
      ? "可选，留空时只按文字作画。"
      : "可选，从图 2 起依次参考服装、姿势或背景。";
  $("materialList").innerHTML = materials
    .map((id, i) => {
      const label = "图 " + (i + offset);
      return `<div class="material">
      <button type="button" class="refcard" data-open="${esc(id)}">${img(id, label)}${label}</button>
      <button type="button" class="link" aria-label="上移${label}" data-up="${i}" ${i === 0 ? "disabled" : ""}>↑</button>
      <button type="button" class="link" aria-label="下移${label}" data-down="${i}" ${i === materials.length - 1 ? "disabled" : ""}>↓</button>
      <button type="button" class="link" aria-label="移除${label}" data-remove="${i}">×</button>
    </div>`;
    })
    .join("");
  hydrate($("materialList"));
}
function addMaterial(id) {
  const primary = ref || (mode === "bot" ? config.bot : "");
  if (id === primary || materials.includes(id))
    return toast("这张图片已经选中。");
  if (materials.length >= materialLimit())
    return toast("每次最多使用 16 张输入图。");
  materials.push(id);
  renderMaterials();
  return true;
}
function inputCards(d) {
  const inputs = [...(d.ref ? [d.ref] : []), ...(d.reference_images || [])];
  if (!inputs.length) return "";
  return `<div class="input-images"><b>输入图片 · 按提交顺序</b>${inputs
    .map((id, i) => {
      const label =
        i === 0 && d.ref
          ? d.mode === "bot"
            ? "Bot 人设"
            : "编辑底图"
          : "参考图";
      return `<button class="refcard" data-open="${esc(id)}">${img(id, label)}图 ${i + 1} · ${label}</button>`;
    })
    .join("")}</div>`;
}
function setMode(next, id = "", previous = "") {
  mode = next;
  ref = id;
  oldIdentity = previous;
  all("[data-mode]").forEach((el) =>
    el.classList.toggle("active", el.dataset.mode === mode),
  );
  const use = ref || (mode === "bot" ? config.bot : "");
  materials = materials.filter((id) => id !== use);
  renderMaterials();
  $("identityPreview").hidden = mode !== "bot" || !use;
  $("identityTitle").textContent = oldIdentity
    ? "沿用当时的形象提示词"
    : "自动附加形象提示词";
  $("identityText").textContent = oldIdentity || config.identity || "";
  $("prompt").placeholder =
    mode === "bot"
      ? "只写这次的场景，比如在落雪的车站回头微笑，半身近景，车窗映出暖光…"
      : mode === "edit"
        ? "写清想改哪里、改成什么样，以及需要保留的部分…"
        : defaultHint;
  const title =
    mode === "edit"
      ? "从画廊选择需要编辑的作品"
      : use
        ? ref
          ? "使用历史参考图"
          : "使用当前 Bot 形象"
        : "先设置 Bot 形象";
  $("refcard").hidden = mode === "text";
  $("refcard").innerHTML =
    `${use ? img(use, "参考图") : icon("plus")}<span>图 1 · ${mode === "edit" && use ? "编辑底图" : title}<br><small>${use ? "点击更换" : "选择参考图"}</small></span>`;
  hydrate($("refcard"));
}
function setSize(next) {
  size = next;
  all("[data-size]").forEach((el) =>
    el.classList.toggle("active", el.dataset.size === next),
  );
  $("custom").hidden = next !== "custom";
  $("dimensions").textContent =
    next === "custom" ? "" : next.replace("x", " × ");
}
function resetForm() {
  materials = [];
  $("generate").reset();
  $("advanced").open = false;
  $("provider").value = config.provider || "";
  setMode("text");
  setSize("1024x1024");
}
function openProvider(id) {
  editProvider = id;
  const p = config.providers.find((item) => item.id === id);
  for (const k of ["name", "base", "model"]) $(k).value = p?.[k] || "";
  $("key").value = "";
  $("key").placeholder = p ? "留空保留原密钥" : "填写密钥";
  $("default").checked = !config.provider || config.provider === id;
  $("default").disabled = $("default").checked;
  $("configTitle").textContent = p ? "编辑连接" : "添加连接";
  $("providerBox").showModal();
}
async function settings(preferred = "") {
  config = await get("settings");
  const current = preferred || $("provider").value || config.provider;
  $("provider").innerHTML =
    config.providers
      .map(
        (p) =>
          `<option value="${p.id}">${esc(p.name)} · ${esc(p.model)}</option>`,
      )
      .join("") || '<option value="">尚未连接供应商</option>';
  $("provider").value = current;
  $("connections").innerHTML =
    config.providers
      .map(
        (p) =>
          `<div class="panel connection"><div><h2 class="ellipsis">${esc(p.name)}${p.id === config.provider ? '<span class="tag">聊天默认</span>' : ""}</h2><div class="ellipsis">${esc(p.model)}</div><small class="ellipsis">${esc(p.base)}</small></div><div class="tools">${p.id !== config.provider ? `<button data-default="${p.id}">设为默认</button>` : ""}<button data-provider="${p.id}">编辑</button></div></div>`,
      )
      .join("") || '<div class="empty">添加第一个连接即可开始生图。</div>';
  $("portrait").innerHTML = config.bot
    ? img(config.bot, "当前 Bot 形象")
    : icon("user");
  $("portraitTitle").textContent = config.bot
    ? "已启用参考图"
    : "尚未添加参考图";
  $("take").hidden = $("unset").hidden = !config.bot;
  $("identityForm").hidden = !config.bot;
  const input = $("identityPrompt");
  if (input.dataset.ref !== config.bot || input.value === input.defaultValue) {
    input.value = input.defaultValue = config.identity;
    input.dataset.ref = config.bot;
  }
  $("refs").innerHTML =
    config.refs
      .map(
        (p) =>
          `<div class="tile"><button class="cover" data-open="${p.id}">${img(p.id, "形象")}</button><div><small>${time(p.created)}</small><br>${p.id === config.bot ? "<b>使用中</b>" : `<button class="link" data-bot="${p.id}">设为当前形象</button>`}</div></div>`,
      )
      .join("") || '<div class="empty">上传的参考图将保存在这里。</div>';
  hydrate($("bot"));
  setMode(mode, ref, ref ? oldIdentity : "");
}
function heart(a) {
  return `<button class="link heart ${a.favorite ? "active" : ""}" data-fav="${a.id}" aria-pressed="${!!a.favorite}" aria-label="收藏作品">${icon("heart")}</button>`;
}
async function gallery(append = false) {
  const seq = ++searchSeq;
  const result = await get("gallery", {
    q: $("q").value,
    mode: $("kind").value,
    favorite: favoriteOnly ? "1" : "0",
    offset: append ? offset : 0,
  });
  if (seq !== searchSeq) return;
  if (!append) {
    $("tiles").replaceChildren();
    offset = 0;
  }
  offset += result.items.length;
  $("count").textContent = result.total + " 张";
  $("more").hidden = offset >= result.total;
  $("tiles").insertAdjacentHTML(
    "beforeend",
    result.items
      .map(
        (a) => `<article class="tile">
    <button class="cover" data-open="${a.id}">${img(a.id)}</button>
    <div><b class="ellipsis">${esc(a.prompt)}</b><div class="between"><small class="ellipsis">${esc(a.model)}</small>${heart(a)}</div>
    <small>${time(a.created)}</small><div class="between"><button class="link" data-material="${a.id}">加为参考</button><button class="link" data-edit="${a.id}">编辑</button></div></div></article>`,
      )
      .join(""),
  );
  if (!result.total)
    $("tiles").innerHTML = '<div class="empty">没有符合条件的作品</div>';
  hydrate($("tiles"));
}
function placeholder(title, message, action = "") {
  $("stage").innerHTML =
    `<div class="placeholder"><img class="logo" src="icon.svg" alt=""><b>${esc(title)}</b><p>${esc(message)}</p>${action}</div>`;
  $("caption").replaceChildren();
}
async function showcase(id) {
  selected = id;
  focusedJob = "";
  all("[data-show]").forEach((el) =>
    el.classList.toggle("active", el.dataset.show === id),
  );
  const { image: a, job: j } = await get("detail", { id });
  if (selected !== id) return;
  const d = j.detail;
  $("stage").innerHTML = img(id, "查看原图和参数");
  const artwork = $("stage").firstElementChild;
  artwork.dataset.open = id;
  hydrate($("stage"));
  $("caption").innerHTML =
    `<div class="between"><div><b class="ellipsis">${esc(d.prompt)}</b><small class="ellipsis">${esc(d.provider.model)} · ${a.width} × ${a.height} · ${duration(j)}</small></div>
  <div class="tools">${heart(a)}<button data-open="${id}">查看参数</button><button data-download="${id}" data-ext="${a.ext}" aria-label="下载原图">${icon("down")}</button></div></div>`;
  const full = await get("preview", { id, full: "1" });
  if (artwork.isConnected) {
    artwork.removeAttribute("data-img");
    artwork.src = full.src;
  }
}
async function refresh(keepStage = false) {
  const { items, total } = await get("gallery");
  savedCount = total;
  $("total").textContent = total + " 张作品";
  $("recent").innerHTML =
    items
      .slice(0, 10)
      .map(
        (a) =>
          `<button data-show="${a.id}" class="${a.id === selected ? "active" : ""}">${img(a.id)}</button>`,
      )
      .join("") || "<small>工作台和聊天生成的图片都会保存在这里。</small>";
  hydrate($("recent"));
  if (keepStage) return;
  if (total && !selected && !focusedJob) await showcase(items[0].id);
  if (!total && !focusedJob) {
    if (!config.providers.length)
      placeholder(
        "连接第一个绘图模型",
        "添加 OpenAI Images 兼容接口，开始创作。",
        '<button data-tab="connect">设置供应商 →</button>',
      );
    else placeholder("准备好创作了", "填写画面描述，生成结果会显示在这里。");
  }
}
async function detail(id) {
  const { image: a, job: j } = await get("detail", { id }),
    d = j?.detail;
  const modal = $("details");
  const line = (k, v) => `<dt>${k}</dt><dd>${esc(v)}</dd>`;
  const words = (k, v) => `<b>${k}</b><div class="words">${esc(v)}</div>`;
  const revised = a.response?.revised_prompt || d?.response?.revised_prompt;
  const reported = d?.response?.model || a.response?.model;
  modal.innerHTML = `<div class="split"><div class="large">${img(id, "原图")}</div><div class="modal">
  <div class="between"><h2>${d ? "作品详情" : "参考图"}</h2><button data-close aria-label="关闭">×</button></div>
  <div class="tools"><button data-download="${id}" data-ext="${a.ext}">${icon("down")}原图</button>${d ? `<button data-record="${id}">下载记录</button>${heart(a)}` : ""}</div>
  <dl>${a.uid ? line("图片编号", a.uid) : ""}${d?.media_ids?.length ? line("输入顺序", d.media_ids.join(" → ")) : ""}${line("保存时间", time(a.created))}${line("实际尺寸", a.width + " × " + a.height + " · " + a.ext.toUpperCase())}
  ${d ? line("来源", labels[d.source] + " · " + labels[d.mode]) + line("供应商", d.provider.name) + line("请求模型", d.provider.model) + (reported && reported !== d.provider.model ? line("返回模型", reported) : "") + line("用时", duration(j)) : ""}</dl>
  ${
    d
      ? `${d.original !== d.prompt ? words("用户原话", d.original) : ""}${words("提示词", d.prompt)}
  ${d.request.prompt !== d.prompt ? words("实际提交", d.request.prompt) : ""}${revised ? words("模型改写", revised) : ""}
  ${d.start_message ? words("Bot 开场白" + (d.start_message.sent === false ? " · 发送未确认" : ""), d.start_message.text) : ""}
  ${d.afterword ? words("Bot 回应" + (d.afterword.fallback ? " · 备用文案" : "") + (d.afterword.sent === false ? " · 发送失败" : ""), d.afterword.text) : ""}
  ${inputCards(d)}
  <details><summary>请求与返回参数</summary><pre>${esc(JSON.stringify({ endpoint: d.provider.base + d.route, request: d.request, response: d.response, image: a.response }, null, 2))}</pre></details>
  <div class="tools"><button class="primary" data-reuse="${id}">复用参数</button><button data-edit="${id}">用作底图</button></div>`
      : ""
  }
  <div class="tools"><button class="link" data-material="${id}">加为参考</button><button class="link" data-bot="${id}">设为 Bot 形象</button></div></div></div>`;
  if (!modal.open) modal.showModal();
  modal.scrollTop = 0;
  hydrate(modal);
  const image = modal.querySelector(".large img");
  const full = await get("preview", { id, full: "1" });
  if (image.isConnected) {
    image.removeAttribute("data-img");
    image.src = full.src;
  }
}
async function reuse(id) {
  const {
    job: { detail: d },
  } = await get("detail", { id });
  resetForm();
  const identity =
    d.mode === "bot"
      ? d.identity || d.request.prompt.slice(0, -d.prompt.length).trimEnd()
      : "";
  materials = [...(d.reference_images || [])];
  setMode(d.mode, d.ref, identity);
  $("prompt").value = d.prompt;
  const {
    model,
    prompt,
    n,
    size: s = "",
    quality = "",
    background = "",
    output_format = "",
    ...extra
  } = d.request;
  const provider = config.providers.find(
    (p) =>
      p.id === d.provider.id && p.model === model && p.base === d.provider.base,
  );
  $("provider").value = provider?.id || "";
  if (!provider) toast("原连接已变更，请重新选择供应商。");
  for (const [k, v] of Object.entries({
    n,
    quality,
    background,
    output_format,
  }))
    $(k).value = v;
  if (all("[data-size]").some((el) => el.dataset.size === s)) setSize(s);
  else {
    setSize("custom");
    $("custom").value = s;
  }
  $("extra").value = Object.keys(extra).length
    ? JSON.stringify(extra, null, 2)
    : "";
  $("advanced").open = !!(background || output_format || $("extra").value);
  tabTo("make");
}
async function poll() {
  const { jobs } = await get("jobs");
  const active = jobs.filter((j) => ["running", "queued"].includes(j.state));
  $("pending").hidden = !active.length;
  $("pending").textContent = active.length;
  const key = jobs.map((j) => j.id + j.state).join("-");
  if (key === lastJobs && !focusedJob) return;
  const changed = lastJobs !== null && lastJobs !== key;
  lastJobs = key;
  $("jobs").innerHTML =
    jobs
      .map(
        (j) =>
          `<div class="job">${j.cover ? `<button class="link" data-open="${j.cover}">${img(j.cover)}</button>` : icon("clock")}<div><b class="ellipsis">${esc(j.prompt)}</b><small class="ellipsis">${esc(j.model)} · ${time(j.created)}</small></div><span class="tag">${labels[j.state]}</span>${j.error ? `<p>${esc(j.error)}</p>` : ""}</div>`,
      )
      .join("") || "<small>还没有绘图任务</small>";
  if ($("tasks").open) hydrate($("jobs"));
  const mine = jobs.find((j) => j.id === focusedJob);
  if (mine && !active.includes(mine)) {
    focusedJob = "";
    if (mine.cover) await showcase(mine.cover);
    else placeholder(labels[mine.state], mine.error);
    if (mine.error) toast(mine.error);
  }
  if (changed || (mine && !active.includes(mine))) {
    await refresh(!!mine && !mine.cover);
    if (tab === "gallery") await gallery();
  }
}
document.addEventListener("click", async (e) => {
  const el = e.target.closest("button,[data-open]");
  if (!el) return;
  const d = el.dataset;
  if ("close" in d) {
    el.closest("dialog").close();
    return;
  }
  if (d.tab) tabTo(d.tab);
  if (d.material && addMaterial(d.material)) {
    $("details").close();
    tabTo("make");
  }
  if ("remove" in d) {
    materials.splice(Number(d.remove), 1);
    renderMaterials();
  }
  if ("up" in d || "down" in d) {
    const i = Number(d.up ?? d.down);
    const j = i + ("up" in d ? -1 : 1);
    [materials[i], materials[j]] = [materials[j], materials[i]];
    renderMaterials();
  }
  if (d.mode) setMode(d.mode);
  if (d.size) setSize(d.size);
  if (d.show) await showcase(d.show);
  if (d.open) {
    $("tasks").close();
    await detail(d.open);
  }
  if (d.provider) openProvider(d.provider);
  if (d.default) {
    await post("select", { name: "provider", id: d.default });
    await settings(d.default);
    toast("已更新默认连接");
  }
  if (d.fav) {
    const value = el.getAttribute("aria-pressed") !== "true";
    await post("favorite", { id: d.fav, value });
    all("[data-fav]")
      .filter((b) => b.dataset.fav === d.fav)
      .forEach((b) => {
        b.classList.toggle("active", value);
        b.setAttribute("aria-pressed", String(value));
      });
    if (favoriteOnly) gallery();
  }
  if (d.download)
    await bridge.download(
      "download",
      { id: d.download },
      d.download + "." + d.ext,
    );
  if (d.record)
    await bridge.download("record", { id: d.record }, d.record + ".json");
  if (d.bot) {
    await post("select", { name: "bot", id: d.bot });
    $("details").close();
    if (mode === "bot") ref = "";
    await settings();
    toast("已设为 Bot 形象");
  }
  if (d.reuse) {
    $("details").close();
    await reuse(d.reuse);
  }
  if (d.edit) {
    $("details").close();
    setMode("edit", d.edit);
    tabTo("make");
    $("prompt").focus();
  }
});
$("resetForm").onclick = resetForm;
$("resetIdentity").onclick = () => {
  $("identityPrompt").value = config.default_identity;
  $("identityPrompt").focus();
};
$("identityForm").onsubmit = async (e) => {
  e.preventDefault();
  const input = $("identityPrompt"),
    id = input.dataset.ref,
    prompt = input.value;
  await busy($("saveIdentity"), async () => {
    const result = await post("identity", { id, prompt });
    if (config.bot === id) {
      config.identity = input.defaultValue = result.identity;
      if (input.value === prompt) input.value = result.identity;
      setMode(mode, ref, oldIdentity);
    }
    toast("已为这张参考图保存形象提示词");
  });
};
$("refcard").onclick = () => tabTo(mode === "bot" ? "bot" : "gallery");
$("addMaterial").onclick = () => $("materials").click();
$("materials").onchange = async () => {
  const files = Array.from($("materials").files);
  $("materials").value = "";
  if (!files.length) return;
  if (files.length + materials.length > materialLimit())
    return toast("含底图或人设图在内，最多使用 16 张图片。");
  if (files.some((f) => f.size > 32 * 1024 * 1024))
    return toast("每张参考图不能超过 32 MiB。");
  await busy($("addMaterial"), async () => {
    uploading = true;
    $("addMaterial").textContent = "上传中…";
    const selection = materials;
    try {
      for (const file of files) {
        const asset = await bridge.upload("material", file);
        if (selection !== materials)
          return toast("参考图选择已改变，已停止本次添加。");
        addMaterial(asset.id);
      }
    } finally {
      uploading = false;
      $("addMaterial").innerHTML = icon("plus") + "上传";
    }
  });
};
$("take").onclick = () => {
  setMode("bot");
  tabTo("make");
  $("prompt").focus();
};
$("unset").onclick = async () => {
  await post("select", { name: "bot", id: "" });
  if (mode === "bot") ref = "";
  await settings();
};
$("upload").onclick = () => $("file").click();
$("file").onchange = async () => {
  const file = $("file").files[0];
  $("file").value = "";
  if (!file) return;
  if (file.size > 32 * 1024 * 1024) return toast("图片不能超过 32 MiB。");
  await busy($("upload"), async () => {
    await bridge.upload("upload", file);
    if (mode === "bot") ref = "";
    await settings();
    toast("参考图已保存并启用");
  });
};
$("add").onclick = () => openProvider("");
$("providerBox").onclose = () => {
  $("key").value = "";
};
$("providerForm").onsubmit = async (e) => {
  e.preventDefault();
  await busy(
    e.submitter || $("providerForm").querySelector(".primary"),
    async () => {
      const row = await post("save", {
        id: editProvider,
        name: $("name").value,
        base: $("base").value,
        model: $("model").value,
        key: $("key").value,
        default: $("default").checked,
      });
      $("providerBox").close();
      await settings(row.id);
      if (!savedCount) await refresh();
      toast("连接已保存");
    },
  );
};
$("favFilter").onclick = () => {
  favoriteOnly = !favoriteOnly;
  $("favFilter").classList.toggle("active", favoriteOnly);
  gallery();
};
$("q").oninput = () => {
  clearTimeout(debounce);
  debounce = setTimeout(() => gallery(), 250);
};
$("kind").onchange = () => gallery();
$("more").onclick = () => gallery(true);
$("queue").onclick = async () => {
  $("tasks").showModal();
  await poll();
  hydrate($("jobs"));
};
$("generate").onsubmit = async (e) => {
  e.preventDefault();
  if (uploading) return toast("请等待参考图上传完毕。");
  if (materials.length > materialLimit())
    return toast("含底图或人设图在内，最多使用 16 张图片。");
  if (!$("provider").value) {
    tabTo("connect");
    return toast("请先选择供应商。");
  }
  if (mode === "bot" && !ref && !config.bot) {
    tabTo("bot");
    return toast("请先上传参考图。");
  }
  if (mode === "edit" && !ref) {
    tabTo("gallery");
    return toast("请先选择作品并点击编辑。");
  }
  let extra = {};
  try {
    extra = JSON.parse($("extra").value.trim() || "{}");
  } catch {
    return toast("附加参数需要有效的 JSON。");
  }
  const data = {
    mode,
    ref,
    reference_images: [...materials],
    extra,
    size: size === "custom" ? $("custom").value : size,
    n: Number($("n").value),
  };
  if (mode === "bot") {
    data.ref = ref || config.bot;
    data.identity = oldIdentity || config.identity;
  }
  for (const k of [
    "prompt",
    "provider",
    "quality",
    "background",
    "output_format",
  ])
    data[k] = $(k).value;
  await busy($("create"), async () => {
    const job = await post("create", data);
    focusedJob = job.id;
    selected = "";
    placeholder("绘制中…", "可以离开工作台，完成后作品会自动保存到画廊。");
    if (innerWidth <= 760) $("stage").scrollIntoView({ behavior: "smooth" });
    await poll();
  });
};
async function start() {
  if (!bridge)
    return placeholder("暂时无法连接", "请从 AstrBot 管理面板打开绘图工作台。");
  await bridge.ready();
  setSize(size);
  await settings();
  await Promise.all([refresh(), poll()]);
  let timer;
  async function tick() {
    try {
      if (!document.hidden) await poll();
    } catch (e) {
      if (focusedJob) report(e);
    }
    clearTimeout(timer);
    timer = setTimeout(tick, focusedJob || !$("pending").hidden ? 2500 : 16000);
  }
  $("generate").addEventListener("submit", () => {
    clearTimeout(timer);
    timer = setTimeout(tick, 2500);
  });
  timer = setTimeout(tick, 3000);
}
start().catch(report);
