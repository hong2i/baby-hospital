"use strict";

const $ = (s) => document.querySelector(s);
const S = {
  symptoms: [], children: [], settings: { warn_days: 5, warn_visits: 3 },
  episodes: [], hospitals: [], pending_payments: [],
};
const PALETTE = ["#257de0", "#e0527a", "#2fa36b", "#e0912f", "#8a5fd0", "#17a2b8"];
const STATUS_LABEL = { better: "나아짐", same: "그대로", worse: "나빠짐" };
const EFFECT_LABEL = { worked: "들음", not_worked: "안 들음", unknown: "모름" };
const REASON_LABEL = { no_effect: "약 안 들음", no_improve: "호전 없음", distance: "거리", other: "기타" };

/* ---------- helpers ---------- */
function el(tag, attrs = {}, ...kids) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") n.className = v;
    else if (k === "text") n.textContent = v;
    else if (k === "style") n.style.cssText = v; // CSSOM: CSP(style-src 'self')에서 허용
    else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
    else n.setAttribute(k, v === true ? "" : v);
  }
  for (const c of kids.flat()) if (c !== null && c !== undefined && c !== false) n.append(c);
  return n;
}
function todayStr() {
  const d = new Date();
  d.setMinutes(d.getMinutes() - d.getTimezoneOffset());
  return d.toISOString().slice(0, 10);
}
const toDate = (s) => new Date(s + "T00:00:00");
const dayDiff = (a, b) => Math.round((toDate(b) - toDate(a)) / 864e5);
const md = (s) => { const [, m, d] = s.split("-"); return `${+m}/${+d}`; };
const won = (n) => (n === null || n === undefined) ? "" : Number(n).toLocaleString("ko-KR") + "원";
const avg = (a) => a.length ? a.reduce((x, y) => x + y, 0) / a.length : null;
const fmt1 = (x) => x === null ? "–" : (Math.round(x * 10) / 10).toString();

let toastTimer;
function toast(msg, bad = false) {
  const t = $("#toast");
  t.textContent = msg;
  t.className = "show" + (bad ? " bad" : "");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.className = ""; }, bad ? 4500 : 2600);
}

async function api(method, url, body) {
  const opt = { method, headers: {} };
  if (body !== undefined) {
    opt.headers["Content-Type"] = "application/json";
    opt.body = JSON.stringify(body);
  }
  let res;
  try { res = await fetch(url, opt); }
  catch { throw new Error("서버에 연결할 수 없어요. NAS와 네트워크를 확인하세요"); }
  if (res.status === 401) { location.href = "/login"; throw new Error("로그인이 필요해요"); }
  let data = null;
  try { data = await res.json(); } catch { /* 본문 없음 */ }
  if (!res.ok) throw new Error((data && data.error) || `요청 실패 (${res.status})`);
  return data;
}

async function reload() {
  const d = await api("GET", "/api/state");
  Object.assign(S, d);
  render();
}

/* ---------- 아이 선택 ---------- */
const STORE_KEY = "babycare.child";
let sel = "all";
try { sel = localStorage.getItem(STORE_KEY) || "all"; } catch { /* 저장소 사용 불가 */ }
const activeChildren = () => S.children.filter((c) => !c.archived);
const childById = (id) => S.children.find((c) => c.id === id);
const childColor = (c) => c.color || PALETTE[Math.max(S.children.indexOf(c), 0) % PALETTE.length];
function curSel() { // 'all' 또는 아이 id (보이는 아이가 한 명이면 그 아이)
  const act = activeChildren();
  if (act.length === 1) return act[0].id;
  return act.some((c) => String(c.id) === String(sel)) ? +sel : "all";
}
function childTag(id, small = false) {
  const c = childById(id);
  if (!c) return null;
  return el("span", { class: "ctag" + (small ? " small" : "") },
    el("i", { class: "cdot", style: `background:${childColor(c)}` }), c.name);
}
const childName = (id) => (childById(id) || {}).name || "";
const showChildTag = () => curSel() === "all" && S.children.length > 1;
const scoped = () => { const c = curSel(); return c === "all" ? S.episodes : S.episodes.filter((e) => e.child_id === c); };

function renderChildBar() {
  const bar = $("#childBar"), act = activeChildren();
  if (act.length <= 1) { bar.replaceChildren(...[act[0] ? childTag(act[0].id, true) : null].filter(Boolean)); return; }
  const cur = curSel();
  const chip = (val, ...kids) => el("button", { type: "button", class: "chip", "aria-pressed": String(cur === val),
    onclick: () => {
      sel = val;
      try { localStorage.setItem(STORE_KEY, String(val)); } catch { /* 무시 */ }
      render();
    } }, ...kids);
  bar.replaceChildren(chip("all", "전체"),
    ...act.map((c) => chip(c.id, el("i", { class: "cdot", style: `background:${childColor(c)}` }), c.name)));
}

/* ---------- derived ---------- */
const symName = (id) => (S.symptoms.find((s) => s.id === id) || {}).name || "?";
const epLabel = (ep) => ep.symptom_ids.map(symName).join("·") || "아픔";
/* 기간: 방문일(visited_on) 기준. 올해 = 1/1~, 최근 12개월 = 이번 달 포함 12개월(11개월 전 1일~) */
function periodFrom() {
  const p = $("#period").value, t = todayStr();
  if (p === "year") return `${t.slice(0, 4)}-01-01`;
  if (p === "12m") { const d = toDate(t); d.setDate(1); d.setMonth(d.getMonth() - 11); return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-01`; }
  return null;
}
const visitIn = (v) => { const f = periodFrom(); return !f || v.visited_on >= f; };
const epStartIn = (ep) => { const f = periodFrom(); return !f || ep.started_on >= f; }; // '아픈 횟수' 기준: 첫 증상일
const inPeriod = (ep) => epStartIn(ep) || ep.visits.some(visitIn); // 목록: 이 기간에 시작했거나 방문이 있는 기록
const findEp = (id) => S.episodes.find((e) => e.id === id);
const lastVisitOn = (ep) => ep && ep.visits.length ? ep.visits.reduce((m, v) => (v.visited_on > m ? v.visited_on : m), "") : null;
const recoverBeforeVisit = (last) => `${md(last)}에 방문 기록이 있어요. 회복일은 그 이후여야 해요`;
const rangeText = (ep) => `${md(ep.started_on)} ~ ${ep.recovered_on ? md(ep.recovered_on) : "진행 중"}`;
const flowShort = (flow) => flow.map((f) => `${f.hospital} ${f.visits}회`).join(" → ");

/* ---------- render ---------- */
function render() {
  renderChildBar();
  renderWarnings();
  renderPayments();
  renderOngoing();
  renderStats();
  renderTimeline();
}

function renderWarnings() {
  const box = $("#warnings");
  const eps = scoped().filter((e) => e.warning_status);
  box.hidden = !eps.length;
  box.replaceChildren(...eps.map((e) => el("button", { class: "warn-item" + (e.warning ? "" : " soft"), type: "button", onclick: () => openDetail(e.id),
    text: `${childName(e.child_id)}: ${warnText(e)}` })));
}
// warning_status: "no_improve"(증상 변화 기록이 있는데 호전 아님) | "no_record"(기록 자체가 없음 → 기록 권유만)
const warnText = (e) => `${e.days_sick}일째·병원 ${e.visit_count}회` +
  (e.warning ? `, 호전 기록 없음 — ${e.warning_message}` : ` — ${e.warning_message}`);

function renderOngoing() {
  const box = $("#ongoing");
  box.replaceChildren();
  const live = scoped().filter((e) => e.ongoing);
  if (!live.length) {
    box.append(el("div", { class: "card" },
      el("div", { text: "지금 아픈 기록이 없어요" }),
      el("div", { class: "hint", text: "아프기 시작하면 아래 버튼으로 기록을 시작하세요." })));
    return;
  }
  for (const ep of live) {
    const last = ep.visits[ep.visits.length - 1];
    box.append(el("div", { class: "card live" },
      showChildTag() ? el("div", {}, childTag(ep.child_id)) : null,
      el("div", {}, ep.symptom_ids.map((id) => el("span", { class: "tag", text: symName(id) }))),
      el("div", { class: "big", text: `병원 ${ep.visit_count}회` }),
      el("div", { class: "hint", text:
        `${md(ep.started_on)}부터 ${ep.days_sick}일째` +
        (ep.hospital_flow.length ? ` · 병원: ${ep.hospital_flow.map((f) => f.hospital).join(" → ")}` : " · 아직 병원 안 감") +
        (last ? ` · 마지막 방문 ${md(last.visited_on)}` : "") }),
      ep.warning_status ? el("div", { class: "warn-line" + (ep.warning ? "" : " soft"), text: ep.warning ? "호전 기록 없음" : ep.warning_message }) : null,
      el("div", { class: "row-btns" },
        el("button", { class: "primary", type: "button", text: "병원 다녀왔어요", onclick: () => openVisit(ep.id) }),
        el("button", { class: "secondary", type: "button", text: "다 나았어요", onclick: () => openRecover(ep.id) })),
      el("button", { class: "ghost small", type: "button", text: "자세히 보기", onclick: () => openDetail(ep.id) })));
  }
}

function renderStats() {
  const cur = curSel(), box = $("#stats");
  const kids = cur === "all" ? S.children : [childById(cur)].filter(Boolean);
  // 아이별로 따로 계산한다 (섞지 않음). 아픈 횟수=기간 안에 시작한 기록, 방문·비용=기간 안에 다녀온 방문만
  const groups = kids.map((c) => {
    const all = S.episodes.filter((e) => e.child_id === c.id);
    return [c, all.filter(epStartIn), all.flatMap((e) => e.visits).filter(visitIn)];
  }).filter(([, eps, vs]) => cur !== "all" || eps.length || vs.length);
  if (!groups.length) { box.replaceChildren(el("div", { class: "empty", text: "아직 기록이 없어요" })); return; }
  box.replaceChildren(
    el("p", { class: "hint", text: "아픈 횟수는 첫 증상일이 이 기간인 기록, 병원 방문·비용은 이 기간에 다녀온 방문만 센 값이에요. 평균은 다 나은 기록만 계산해요." }),
    ...groups.map(([c, eps, vs]) => statsBlock(c, eps, vs, cur === "all")));
}
function monthRows(c) { // 서버가 센 월별 방문 수를, 기간 안에서 처음 방문한 달부터 이번 달까지 (사이의 0회인 달도 표시)
  const cnt = new Map(((c.summary || {}).monthly_visits || []).map((m) => [m.month, m.count]));
  const t = todayStr(), end = t.slice(0, 7), f = periodFrom();
  const start = [...cnt.keys()].filter((k) => cnt.get(k) && (!f || k >= f.slice(0, 7))).sort()[0];
  if (!start) return [];
  const out = [];
  let [y, m] = start.split("-").map(Number);
  for (let guard = 0; guard < 600; guard++) {
    const key = `${y}-${String(m).padStart(2, "0")}`;
    out.push([key, cnt.get(key) || 0]);
    if (key >= end) break;
    if (++m > 12) { m = 1; y++; }
  }
  return out;
}
function monthChart(c) {
  const rows = monthRows(c), max = Math.max(1, ...rows.map((r) => r[1]));
  if (!rows.some((r) => r[1])) return el("div", { class: "empty", text: "이 기간에 병원 방문이 없어요" });
  return el("div", { class: "mchart" }, rows.map(([k, n], i) => el("div", { class: "mcol" },
    el("span", { class: "mn", text: n ? String(n) : "" }),
    el("span", { class: "mtrack" }, el("i", { class: "mbar", style: `height:${(n / max) * 100}%` })),
    el("span", { class: "ml", text: `${Number(k.slice(5))}월` }),
    el("span", { class: "my", text: i === 0 || k.endsWith("-01") ? `'${k.slice(2, 4)}` : "" }))));
}
function statsBlock(c, eps, visits, named) {
  const done = eps.filter((e) => !e.ongoing);
  const er = visits.filter((v) => v.kind !== "외래").length;
  const cost = visits.reduce((s, v) => s + (v.cost || 0), 0);
  const rec = (c.summary || {}).recurrence || {};
  const last = rec.last;
  const kpis = [
    ["아픈 횟수", `${eps.length}번`],
    ["한 번 아플 때 평균 병원 (나은 기록만)", done.length ? `${fmt1(avg(done.map((e) => e.visit_count)))}회` : "–"],
    ["평균 아픈 기간 (나은 기록만)", done.length ? `${fmt1(avg(done.map((e) => e.days_sick)))}일` : "–"],
    ["병원 방문 합계", `${visits.length}회` + (er ? ` (응급·입원 ${er})` : "")],
    ["본인부담 합계", cost ? won(cost) : "–"],
    [last ? `직전 회복 → 다음 발병 (${md(last.from)} → ${md(last.to)}, 전체 기간)` : "직전 회복 → 다음 발병 (전체 기간)", last ? `${last.days}일` : "–"],
    ["회복 → 다음 발병 평균 (전체 기간)", rec.avg_days !== null && rec.avg_days !== undefined ? `${fmt1(rec.avg_days)}일` : "–"],
  ];
  const by = new Map();
  for (const e of eps) for (const sid of e.symptom_ids) {
    if (!by.has(sid)) by.set(sid, { n: 0, doneVisits: [] });
    const r = by.get(sid);
    r.n++;
    if (!e.ongoing) r.doneVisits.push(e.visit_count);
  }
  const rows = [...by.entries()].sort((a, b) => b[1].n - a[1].n);
  const gapOf = (sid) => ((c.summary || {}).by_symptom || []).find((r) => r.symptom_id === sid);
  return el("div", { class: "stat-block" },
    named ? el("h3", {}, childTag(c.id)) : null,
    el("div", { class: "grid" }, kpis.map(([l, v]) =>
      el("div", { class: "kpi" }, el("div", { class: "l", text: l }), el("div", { class: "v", text: v })))),
    el("h3", { text: "증상별 · 한 번 아플 때 평균 병원 방문" }),
    el("div", { class: "grid" }, rows.length ? rows.map(([sid, r]) => {
      const g = gapOf(sid);
      return el("div", { class: "kpi" },
        el("div", { class: "l", text: `${symName(sid)} · ${r.n}번 아픔` }),
        el("div", { class: "v", text: r.doneVisits.length ? `평균 ${fmt1(avg(r.doneVisits))}회` : "–" }),
        g && g.avg_gap_days !== null ? el("div", { class: "l", text: `다음 발병까지 평균 ${fmt1(g.avg_gap_days)}일 (전체 기간)` }) : null);
    }) : [el("div", { class: "empty", text: "아직 기록이 없어요" })]),
    el("h3", { text: "월별 병원 방문" }),
    monthChart(c));
}

function renderTimeline() {
  const box = $("#timeline");
  const eps = scoped().filter(inPeriod);
  if (!eps.length) { box.replaceChildren(el("div", { class: "empty", text: "이 기간에는 기록이 없어요" })); return; }
  const scale = Math.max(14, ...eps.map((e) => e.days_sick));
  box.replaceChildren(...eps.map((ep) => {
    const bar = el("div", { class: "bar", "aria-hidden": "true" },
      el("div", { class: "trk", style: `width:${(ep.days_sick / scale) * 100}%` }),
      ep.visits.map((v) => el("div", {
        class: "dot" + (v.kind !== "외래" ? " er" : ""),
        style: `left:${((dayDiff(ep.started_on, v.visited_on) + 0.5) / scale) * 100}%`,
      })));
    return el("button", { class: "tl-row", type: "button", onclick: () => openDetail(ep.id),
      "aria-label": `${childName(ep.child_id)} ${epLabel(ep)}, ${md(ep.started_on)}부터 ${ep.days_sick}일, 병원 ${ep.visit_count}회` },
      el("div", {},
        el("div", { class: "tl-name" }, showChildTag() ? childTag(ep.child_id) : null, epLabel(ep),
          ep.ongoing ? el("span", { class: "pill-live", text: "진행 중" }) : null),
        el("div", { class: "tl-meta", text: `${md(ep.started_on)} ~ ${ep.recovered_on ? md(ep.recovered_on) : "지금"} · ${ep.days_sick}일` })),
      bar,
      el("div", { class: "cnt" }, String(ep.visit_count), el("small", { text: "회" })));
  }));
}

/* ---------- 비슷했던 지난 기록 ---------- */
function renderSimilar(box, d, showEmpty) {
  const card = (s, other) => el("div", { class: "sim" + (other ? " other" : "") },
    el("div", {}, other ? el("b", { text: `${s.child_name} · ` }) : null,
      s.symptom_ids.map((id) => el("span", { class: "tag", text: symName(id) }))),
    el("div", { class: "hint", text: `${rangeText(s)} · ${s.days_sick}일 · 병원 ${s.visit_count}회` }),
    s.hospital_flow.length ? el("div", { class: "hint", text: flowShort(s.hospital_flow) }) : null,
    s.worked.length ? el("div", { class: "rx-ok", text: `들은 약: ${s.worked.join(", ")}` }) : null,
    s.not_worked.length ? el("div", { class: "rx-no", text: `안 들은 약: ${s.not_worked.join(", ")}` }) : null);
  const same = d.same_child, other = d.other_children;
  box.replaceChildren(...[
    same.length ? el("div", {}, el("h3", { text: "같은 아이의 비슷했던 기록" }), same.map((s) => card(s, false))) : null,
    other.length ? el("div", { class: "sim-box" }, el("h3", { text: "참고: 다른 아이" }),
      el("div", { class: "hint", text: "다른 아이의 약은 참고용이에요. 약은 의사·약사와 상의하세요" }), other.map((s) => card(s, true))) : null,
    !same.length && !other.length && showEmpty ? el("div", { class: "empty", text: "같은 증상의 지난 기록이 없어요" }) : null,
  ].filter(Boolean));
}

/* ---------- payments inbox ---------- */
const payChild = {}; // 결제 id -> 고른 아이 id
function payTargets(p, cid) {
  const sg = p.suggestion.find((s) => s.child_id === cid) || { visits: [], episodes: [] };
  const opt = [], seen = new Set();
  const verb = p.is_cancel ? "차감" : "합산";
  for (const v of sg.visits) { seen.add(v.id); opt.push([`visit:${v.id}`, `${md(p.paid_on)} ${v.hospital} 방문 비용에 ${verb} (같은 날)`]); }
  S.episodes.filter((e) => e.child_id === cid).flatMap((e) => e.visits).filter((v) => !seen.has(v.id))
    .sort((a, b) => (a.visited_on < b.visited_on ? 1 : -1)).slice(0, 4)
    .forEach((v) => opt.push([`visit:${v.id}`, `${md(v.visited_on)} ${v.hospital} 방문 비용에 ${verb}`]));
  if (!p.is_cancel && p.category === "병원") {
    for (const e of sg.episodes) opt.push([`ep:${e.id}`, `새 방문으로 등록: ${e.label}`]);
    opt.push(["new", "새로 아프기 시작으로 등록"]);
  }
  return opt;
}
function renderPayments() {
  const sec = $("#payments"), list = $("#payList");
  const pays = S.pending_payments || [];
  const act = activeChildren();
  sec.hidden = !pays.length;
  $("#payCount").textContent = pays.length ? String(pays.length) : "";
  list.replaceChildren(...pays.map((p) => {
    if (!(p.id in payChild)) {
      const hit = p.suggestion.filter((s) => act.some((c) => c.id === s.child_id));
      payChild[p.id] = act.length === 1 ? act[0].id : hit.length === 1 ? hit[0].child_id : null;
    }
    const cid = payChild[p.id];
    const post = async (path, body, msg) => {
      try { await api("POST", `/api/payments/${p.id}/${path}`, body); toast(msg); await reload(); }
      catch (e) { toast(e.message, true); }
    };
    let target = null;
    if (cid) {
      const opts = payTargets(p, cid);
      const sel2 = el("select", { "aria-label": "어디에 반영할지" }, opts.map(([v, t]) => el("option", { value: v, text: t })));
      target = el("div", {}, sel2, el("div", { class: "row-btns" },
        opts.length ? el("button", { class: "primary small", type: "button", text: "반영", onclick: () => {
          const val = sel2.value;
          if (val === "new") { openEpisode(null, p, cid); return; }
          const [k, id] = val.split(":");
          post("link", { child_id: cid, [k === "visit" ? "visit_id" : "episode_id"]: +id }, "반영했어요");
        } }) : el("div", { class: "hint", text: "반영할 방문이 없어요. 무시하거나 방문을 먼저 추가하세요." })));
    }
    return el("div", { class: "pay" },
      el("div", {}, el("b", { text: p.merchant || "(가맹점 모름)" }), " ",
        el("span", { class: "amt", text: (p.is_cancel ? "-" : "") + won(p.amount) })),
      el("div", { class: "hint", text: `${md(p.paid_on)} · ${p.category}${p.is_cancel ? " · 결제 취소" : ""}` }),
      p.suggestion.map((s) => el("div", { class: "hint", text: `${s.child_name}: 그날 방문 ${s.visits.length}건 · 진행 중인 아픔 ${s.episodes.length}건` })),
      act.length > 1 ? el("div", { class: "chips pay-child" }, act.map((c) => el("button", { type: "button", class: "chip",
        "aria-pressed": String(cid === c.id), onclick: () => { payChild[p.id] = c.id; renderPayments(); } },
        el("i", { class: "cdot", style: `background:${childColor(c)}` }), c.name))) : null,
      act.length > 1 && !cid ? el("div", { class: "hint", text: "어느 아이 결제인지 골라 주세요" }) : null,
      target,
      el("div", { class: "row-btns" },
        el("button", { class: "secondary small", type: "button", text: "아이 진료 아님", onclick: () => post("not_child", {}, "아이 진료가 아닌 결제로 처리했어요") }),
        el("button", { class: "secondary small", type: "button", text: "무시", onclick: () => post("ignore", {}, "무시했어요") })));
  }));
}

/* ---------- dialogs ---------- */
for (const d of document.querySelectorAll("dialog")) {
  d.addEventListener("click", (ev) => {
    if (ev.target.closest("[data-close]")) d.close();
    else if (ev.target === d) d.close(); // 바깥 영역 탭
  });
}
function showPhoto(id) { $("#photoBig").src = `/api/photos/${id}`; $("#dlgPhoto").showModal(); }
function thumb(id, onDelete) {
  return el("div", { class: "thumb" },
    el("img", { src: `/api/photos/${id}`, alt: "사진", loading: "lazy", onclick: () => showPhoto(id) }),
    onDelete ? el("button", { class: "x", type: "button", "aria-label": "사진 삭제", text: "✕", onclick: onDelete }) : null);
}

/* 새 아픔 / 수정 / 결제→새 아픔 */
let epCtx = { id: null, payment: null, selected: new Set(), childId: null };
let simSeq = 0;
async function refreshSimilar() {
  const box = $("#epSimilar"), seq = ++simSeq;
  if (epCtx.id || !epCtx.childId || !epCtx.selected.size) { box.replaceChildren(); return; }
  try {
    const d = await api("GET", `/api/similar?child_id=${epCtx.childId}&symptom_ids=${[...epCtx.selected].join(",")}`);
    if (seq === simSeq) renderSimilar(box, d, false);
  } catch { if (seq === simSeq) box.replaceChildren(); }
}
function drawChips() {
  const box = $("#epChips");
  const show = S.symptoms.filter((s) => s.active || epCtx.selected.has(s.id));
  box.replaceChildren(...show.map((s) => el("button", {
    type: "button", class: "chip", "aria-pressed": String(epCtx.selected.has(s.id)), text: s.name,
    onclick: () => { epCtx.selected.has(s.id) ? epCtx.selected.delete(s.id) : epCtx.selected.add(s.id); $("#epErr").textContent = ""; drawChips(); },
  })));
  refreshSimilar();
}
function openEpisode(id = null, payment = null, childId = null) {
  const ep = id ? findEp(id) : null;
  const act = activeChildren(), cur = curSel();
  const cid = ep ? ep.child_id : childId || (cur !== "all" ? cur : act.length === 1 ? act[0].id : null);
  epCtx = { id, payment, selected: new Set(ep ? ep.symptom_ids : []), childId: cid };
  $("#epTitle").textContent = ep ? "아픔 기록 수정" : "새로 아프기 시작";
  $("#epSub").hidden = !payment;
  $("#epSub").textContent = payment ? `${payment.merchant} ${won(payment.amount)} (${md(payment.paid_on)}) 결제를 첫 방문으로 등록해요. 증상을 고르세요.` : "";
  $("#epDates").hidden = !!payment;
  const pool = act.slice();
  if (cid && !pool.some((c) => c.id === cid) && childById(cid)) pool.push(childById(cid));
  $("#epChild").replaceChildren(...(cid ? [] : [el("option", { value: "", text: "아이를 고르세요" })]),
    ...pool.map((c) => el("option", { value: c.id, text: c.name })));
  $("#epChild").value = cid ? String(cid) : "";
  $("#epChild").disabled = !!(ep || payment);
  $("#epChildRow").hidden = pool.length <= 1 && !!cid;
  $("#epStart").value = ep ? ep.started_on : todayStr();
  $("#epEnd").value = ep && ep.recovered_on ? ep.recovered_on : "";
  $("#epNote").value = ep ? ep.note : "";
  $("#epErr").textContent = "";
  $("#newSym").value = "";
  drawChips();
  if ($("#dlgDetail").open) $("#dlgDetail").close();
  $("#dlgEpisode").showModal();
}
$("#epChild").addEventListener("change", () => {
  epCtx.childId = $("#epChild").value ? +$("#epChild").value : null;
  $("#epErr").textContent = "";
  refreshSimilar();
});
async function addSymptom(inputSel, errSel) {
  const name = $(inputSel).value.trim();
  if (!name) { $(errSel).textContent = "증상 이름을 입력하세요"; return null; }
  try {
    const s = await api("POST", "/api/symptoms", { name });
    $(inputSel).value = ""; $(errSel).textContent = "";
    await reload();
    return s;
  } catch (e) { $(errSel).textContent = e.message; return null; }
}
$("#btnAddSym").addEventListener("click", async () => {
  const s = await addSymptom("#newSym", "#epErr");
  if (s) { epCtx.selected.add(s.id); drawChips(); }
});
$("#newSym").addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); $("#btnAddSym").click(); } });
$("#fEpisode").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const err = $("#epErr");
  if (!epCtx.id && !epCtx.childId) { err.textContent = "아이를 골라 주세요 (아이가 없으면 ⚙ 설정에서 추가)"; return; }
  if (!epCtx.selected.size) { err.textContent = "증상을 하나 이상 고르세요"; return; }
  const ids = [...epCtx.selected];
  try {
    if (epCtx.payment) {
      await api("POST", `/api/payments/${epCtx.payment.id}/link`, { child_id: epCtx.childId, new_episode_symptom_ids: ids });
      toast("새 아픔과 첫 방문으로 등록했어요");
    } else {
      const start = $("#epStart").value, end = $("#epEnd").value;
      if (!start) { err.textContent = "첫 증상 날짜를 입력하세요"; return; }
      if (end && end < start) { err.textContent = "회복일이 첫 증상 날짜보다 빨라요"; return; }
      const lastV = epCtx.id ? lastVisitOn(findEp(epCtx.id)) : null;
      if (end && lastV && end < lastV) { err.textContent = recoverBeforeVisit(lastV); return; }
      const body = { started_on: start, recovered_on: end || null, note: $("#epNote").value, symptom_ids: ids };
      if (epCtx.id) await api("PATCH", `/api/episodes/${epCtx.id}`, body);
      else await api("POST", "/api/episodes", { ...body, child_id: epCtx.childId });
      toast(epCtx.id ? "수정했어요" : "기록을 시작했어요. 병원에 가면 '병원 다녀왔어요'를 누르세요");
    }
    $("#dlgEpisode").close();
    await reload();
  } catch (e) { err.textContent = e.message; }
});
for (const id of ["#epStart", "#epEnd", "#epNote"]) $(id).addEventListener("input", () => { $("#epErr").textContent = ""; });

/* 사진: 긴 변 1600px, JPEG 0.85 로 줄이기 (CSP 때문에 blob: 대신 data: 로 읽는다) */
function fileToJpeg(file) {
  return new Promise((resolve, reject) => {
    const fr = new FileReader();
    fr.onerror = () => reject(new Error("사진을 읽지 못했어요"));
    fr.onload = () => {
      const img = new Image();
      img.onerror = () => reject(new Error("사진 형식을 읽을 수 없어요"));
      img.onload = () => {
        const w0 = img.naturalWidth, h0 = img.naturalHeight;
        const draw = (long) => {
          const k = Math.min(1, long / Math.max(w0, h0));
          const cv = document.createElement("canvas");
          cv.width = Math.max(1, Math.round(w0 * k)); cv.height = Math.max(1, Math.round(h0 * k));
          cv.getContext("2d").drawImage(img, 0, 0, cv.width, cv.height);
          return cv;
        };
        const thumbUrl = draw(120).toDataURL("image/jpeg", 0.7);
        draw(1600).toBlob((blob) => blob ? resolve({ blob, thumb: thumbUrl }) : reject(new Error("사진을 변환하지 못했어요")),
          "image/jpeg", 0.85);
      };
      img.src = fr.result;
    };
    fr.readAsDataURL(file);
  });
}
async function uploadPhoto(vid, blob) {
  let res;
  try { res = await fetch(`/api/visits/${vid}/photos`, { method: "POST", headers: { "Content-Type": "image/jpeg" }, body: blob }); }
  catch { throw new Error("서버에 연결할 수 없어요"); }
  if (res.status === 401) { location.href = "/login"; throw new Error("로그인이 필요해요"); }
  if (!res.ok) {
    let m = null;
    try { m = (await res.json()).error; } catch { /* 본문 없음 */ }
    throw new Error(m || `사진 올리기 실패 (${res.status})`);
  }
}

/* 병원 방문 */
let visitCtx = { id: null };
function drawStatus() {
  $("#vStatus").replaceChildren(...Object.entries(STATUS_LABEL).map(([k, t]) => el("button", {
    type: "button", class: "chip", "aria-pressed": String(visitCtx.status === k), text: t,
    onclick: () => { visitCtx.status = visitCtx.status === k ? null : k; drawStatus(); } })));
}
function drawReason() {
  $("#vReason").replaceChildren(...Object.entries(REASON_LABEL).map(([k, t]) => el("button", {
    type: "button", class: "chip", "aria-pressed": String(visitCtx.reason === k), text: t,
    onclick: () => { visitCtx.reason = visitCtx.reason === k ? null : k; drawReason(); } })));
}
function drawRx() {
  $("#vRx").replaceChildren(...visitCtx.rx.map((r, i) => el("div", { class: "rx-row" },
    el("input", { value: r.name, maxlength: "50", placeholder: "약 이름", "aria-label": "약 이름",
      oninput: (e) => { r.name = e.target.value; } }),
    el("input", { value: r.days, type: "number", inputmode: "numeric", min: "0", max: "365", placeholder: "일", "aria-label": "일수",
      oninput: (e) => { r.days = e.target.value; } }),
    (() => {
      const s = el("select", { "aria-label": "약 효과", onchange: (e) => { r.effect = e.target.value; } },
        Object.entries(EFFECT_LABEL).map(([k, t]) => el("option", { value: k, text: t === "모름" ? "효과 모름" : t })));
      s.value = r.effect;
      return s;
    })(),
    el("button", { class: "ghost", type: "button", text: "✕", "aria-label": "약 지우기",
      onclick: () => { visitCtx.rx.splice(i, 1); drawRx(); } }))));
}
function drawVisitPhotos() {
  $("#vPhotos").replaceChildren(
    ...visitCtx.photoIds.map((id) => thumb(id, async () => {
      if (!confirm("이 사진을 지울까요?")) return;
      try {
        await api("DELETE", `/api/photos/${id}`);
        visitCtx.photoIds = visitCtx.photoIds.filter((x) => x !== id);
        drawVisitPhotos();
        await reload();
      } catch (e) { $("#vErr").textContent = e.message; }
    })),
    ...visitCtx.pending.map((p, i) => el("div", { class: "thumb pending" },
      el("img", { src: p.thumb, alt: "올릴 사진 (저장하면 올라가요)" }),
      el("button", { class: "x", type: "button", "aria-label": "사진 빼기", text: "✕",
        onclick: () => { visitCtx.pending.splice(i, 1); drawVisitPhotos(); } }))));
}
function updateSwitch() {
  const ep = findEp(+$("#vEpisode").value), date = $("#vDate").value, h = $("#vHospital").value.trim();
  let prev = null;
  if (ep) for (const v of ep.visits) if (v.id !== visitCtx.id && v.visited_on <= date) prev = v; // 방문은 날짜순
  visitCtx.switchOn = !!(prev && h && prev.hospital !== h);
  $("#vSwitch").hidden = !visitCtx.switchOn;
  if (visitCtx.switchOn) drawReason();
}
function setHospitalList(ep) {
  const c = ep ? childById(ep.child_id) : null;
  const list = (c && c.hospitals && c.hospitals.length) ? c.hospitals : S.hospitals;
  $("#hospitalList").replaceChildren(...list.map((h) => el("option", { value: h })));
  return list[0] || "";
}
function openVisit(episodeId, visit = null) {
  let pool = scoped();
  const target = episodeId ? findEp(episodeId) : null;
  if (target && !pool.includes(target)) pool = pool.concat(target);
  if (!pool.length) { toast("먼저 '새로 아프기 시작'으로 아픔을 기록하세요", true); return; }
  visitCtx = {
    id: visit ? visit.id : null, origDate: visit ? visit.visited_on : null, origEp: visit ? episodeId : null, status: visit ? visit.symptom_status : null,
    reason: visit ? visit.switch_reason : null, switchOn: false,
    rx: visit ? visit.prescriptions.map((p) => ({ name: p.name, days: p.days === null ? "" : String(p.days), effect: p.effect })) : [],
    photoIds: visit ? visit.photo_ids.slice() : [], pending: [], defaultHospital: "",
  };
  $("#vTitle").textContent = visit ? "방문 기록 수정" : "병원 다녀왔어요";
  const live = pool.filter((e) => e.ongoing), rest = pool.filter((e) => !e.ongoing).slice(0, 15);
  if (target && !live.includes(target) && !rest.includes(target)) rest.push(target);
  const multi = activeChildren().length > 1;
  $("#vEpisode").replaceChildren(...[...live, ...rest].map((e) => el("option", { value: e.id,
    text: `${multi ? childName(e.child_id) + " · " : ""}${epLabel(e)} · ${md(e.started_on)}~${e.recovered_on ? md(e.recovered_on) : "진행 중"}` })));
  if (episodeId) $("#vEpisode").value = String(episodeId);
  visitCtx.defaultHospital = setHospitalList(findEp(+$("#vEpisode").value));
  $("#vDate").value = visit ? visit.visited_on : todayStr();
  $("#vHospital").value = visit ? visit.hospital : visitCtx.defaultHospital;
  for (const r of document.querySelectorAll("#vKind input")) r.checked = r.value === (visit ? visit.kind : "외래");
  $("#vDiag").value = visit ? visit.diagnosis : "";
  $("#vCost").value = visit && visit.cost !== null ? String(visit.cost) : "";
  $("#vNote").value = visit ? visit.note : "";
  $("#vSwitchNote").value = visit ? visit.switch_note : "";
  $("#vMore").open = !!(visit && (visit.cost !== null || visit.note));
  $("#vErr").textContent = "";
  drawStatus(); drawRx(); drawVisitPhotos(); updateSwitch();
  if ($("#dlgDetail").open) $("#dlgDetail").close();
  $("#dlgVisit").showModal();
}
$("#vEpisode").addEventListener("change", () => {
  const prevDefault = visitCtx.defaultHospital;
  visitCtx.defaultHospital = setHospitalList(findEp(+$("#vEpisode").value));
  if (!visitCtx.id && $("#vHospital").value === prevDefault) $("#vHospital").value = visitCtx.defaultHospital;
  updateSwitch();
});
for (const id of ["#vDate", "#vHospital"]) $(id).addEventListener("input", () => { $("#vErr").textContent = ""; updateSwitch(); });
$("#vCost").addEventListener("input", () => { $("#vErr").textContent = ""; });
$("#vRxAdd").addEventListener("click", () => { visitCtx.rx.push({ name: "", days: "", effect: "unknown" }); drawRx(); });
for (const id of ["#vCam", "#vAlbum"]) {
  $(id).addEventListener("change", async (ev) => {
    const files = [...ev.target.files];
    ev.target.value = "";
    for (const f of files) {
      try { visitCtx.pending.push(await fileToJpeg(f)); }
      catch (e) { $("#vErr").textContent = e.message; }
    }
    drawVisitPhotos();
  });
}
$("#fVisit").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const err = $("#vErr");
  const body = {
    episode_id: +$("#vEpisode").value,
    visited_on: $("#vDate").value,
    hospital: $("#vHospital").value.trim(),
    kind: (document.querySelector("#vKind input:checked") || {}).value || "외래",
    diagnosis: $("#vDiag").value,
    cost: $("#vCost").value.replace(/[^\d]/g, "") || null,
    note: $("#vNote").value,
    symptom_status: visitCtx.status || null,
    switch_reason: visitCtx.switchOn ? visitCtx.reason || null : null,
    switch_note: visitCtx.switchOn ? $("#vSwitchNote").value : "",
    prescriptions: visitCtx.rx.filter((r) => r.name.trim()).map((r) => ({
      name: r.name.trim(), days: r.days === "" ? null : Math.floor(+r.days), effect: r.effect })),
  };
  if (!body.episode_id) { err.textContent = "어떤 아픔인지 고르세요"; return; }
  if (!body.visited_on) { err.textContent = "날짜를 입력하세요"; return; }
  if (!body.hospital) { err.textContent = "병원 이름을 입력하세요"; return; }
  const ep = findEp(body.episode_id);
  if (ep && body.visited_on < ep.started_on) { err.textContent = `첫 증상 날짜(${md(ep.started_on)})보다 빠른 날짜예요`; return; }
  const moved = !visitCtx.id || body.visited_on !== visitCtx.origDate || body.episode_id !== visitCtx.origEp;
  if (ep && moved && ep.recovered_on && body.visited_on > ep.recovered_on) {
    err.textContent = `${md(ep.recovered_on)}에 회복으로 기록돼 있어요. 방문 날짜는 회복일 이전이어야 해요`; return;
  }
  const btn = $("#vSave");
  btn.disabled = true;
  try {
    let vid = visitCtx.id, msg;
    if (vid) { await api("PATCH", `/api/visits/${vid}`, body); msg = "수정했어요"; }
    else {
      const r = await api("POST", "/api/visits", body);
      vid = r.id;
      msg = `저장했어요 · 이번 아픔으로 병원 ${r.episode_visit_count}회째`;
    }
    let failed = 0, lastErr = "";
    for (const p of visitCtx.pending) {
      try { await uploadPhoto(vid, p.blob); } catch (e) { failed++; lastErr = e.message; }
    }
    $("#dlgVisit").close();
    await reload();
    if (failed) toast(`방문은 저장했지만 사진 ${failed}장을 올리지 못했어요 (${lastErr}). 수정에서 다시 올려 주세요`, true);
    else toast(msg);
  } catch (e) { err.textContent = e.message; }
  finally { btn.disabled = false; }
});

/* 다 나았어요 */
let recoverId = null;
function openRecover(id) {
  const ep = findEp(id);
  recoverId = id;
  $("#rSub").textContent = `${childName(ep.child_id)} · ${epLabel(ep)} · ${md(ep.started_on)}부터 · 병원 ${ep.visit_count}회`;
  $("#rDate").value = todayStr();
  $("#rErr").textContent = "";
  if ($("#dlgDetail").open) $("#dlgDetail").close();
  $("#dlgRecover").showModal();
}
$("#fRecover").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const ep = findEp(recoverId), d = $("#rDate").value;
  if (!d) { $("#rErr").textContent = "날짜를 입력하세요"; return; }
  if (d < ep.started_on) { $("#rErr").textContent = "첫 증상 날짜보다 빨라요"; return; }
  const lastV = lastVisitOn(ep);
  if (lastV && d < lastV) { $("#rErr").textContent = recoverBeforeVisit(lastV); return; }
  try {
    await api("PATCH", `/api/episodes/${recoverId}`, { recovered_on: d });
    $("#dlgRecover").close();
    toast(`다행이에요. ${dayDiff(ep.started_on, d) + 1}일 동안 병원 ${ep.visit_count}회`);
    await reload();
  } catch (e) { $("#rErr").textContent = e.message; }
});
$("#rDate").addEventListener("input", () => { $("#rErr").textContent = ""; });

/* 상세 */
let detailId = null;
function flowLine(ep) {
  const f = ep.hospital_flow;
  if (!f.length) return "아직 병원 안 감";
  const parts = f.map((h, i) => {
    const next = f[i + 1];
    let why = "";
    if (next && next.switch_reason) {
      const first = ep.visits.find((v) => v.hospital === next.hospital);
      why = `(${REASON_LABEL[next.switch_reason]}${first && first.switch_note ? `: ${first.switch_note}` : ""})`;
    }
    return `${h.hospital} ${h.visits}회${why}`;
  });
  return parts.join(" → ") + (ep.ongoing ? " → 진행 중" : " → 나음");
}
function openDetail(id) {
  const ep = findEp(id);
  if (!ep) return;
  detailId = id;
  const cost = ep.visits.reduce((s, v) => s + (v.cost || 0), 0);
  const firstGap = ep.visits.length ? dayDiff(ep.started_on, ep.visits[0].visited_on) : null;
  $("#dTitle").replaceChildren(...[childTag(ep.child_id), epLabel(ep)].filter(Boolean));
  $("#dSub").textContent =
    `${rangeText(ep)} · ${ep.days_sick}일 · 병원 ${ep.visit_count}회` +
    (firstGap !== null ? ` · 증상 후 ${firstGap}일 만에 첫 방문` : "") + (cost ? ` · ${won(cost)}` : "") +
    (ep.note ? `\n메모: ${ep.note}` : "");
  $("#dSub").style.whiteSpace = "pre-line";
  $("#dWarn").hidden = !ep.warning_status;
  $("#dWarn").className = "warn-line" + (ep.warning ? "" : " soft");
  $("#dWarn").textContent = ep.warning_status ? warnText(ep) : "";
  $("#dFlow").textContent = flowLine(ep);
  $("#dRx").replaceChildren(...(ep.prescriptions.length ? [el("h3", { text: "처방받은 약" }),
    ...ep.prescriptions.map((p) => {
      const v = ep.visits.find((x) => x.id === p.visit_id);
      return el("div", { class: p.effect === "worked" ? "rx-ok" : p.effect === "not_worked" ? "rx-no" : "rx-list",
        text: `${v ? md(v.visited_on) : ""} ${p.name}${p.days !== null ? ` ${p.days}일` : ""} · ${EFFECT_LABEL[p.effect]}` });
    })] : []));
  const others = activeChildren().filter((c) => c.id !== ep.child_id);
  $("#dVisits").replaceChildren(...(ep.visits.length ? ep.visits.map((v, i) => {
    const gap = i ? dayDiff(ep.visits[i - 1].visited_on, v.visited_on) : null;
    const rx = v.prescriptions.map((p) => p.name).join(", ");
    return el("div", { class: "v-item" },
      el("div", { class: "when", text: md(v.visited_on) }),
      el("div", { class: "what" },
        `${v.hospital}${v.kind !== "외래" ? ` (${v.kind})` : ""}`,
        el("small", { text: [v.diagnosis, v.cost !== null ? won(v.cost) : "",
          v.symptom_status ? `증상 ${STATUS_LABEL[v.symptom_status]}` : "", rx ? `약: ${rx}` : "",
          v.photo_ids.length ? `사진 ${v.photo_ids.length}장` : "",
          `증상 ${dayDiff(ep.started_on, v.visited_on) + 1}일째${gap !== null ? ` · 이전 방문 +${gap}일` : ""}`, v.note]
          .filter(Boolean).join(" · ") })),
      el("div", { class: "ops" },
        el("button", { class: "ghost small", type: "button", text: "수정", onclick: () => openVisit(ep.id, v) }),
        others.length ? el("button", { class: "ghost small", type: "button", text: "다른 아이에게도 추가", onclick: () => openCopy(v, ep) }) : null,
        el("button", { class: "ghost small", type: "button", text: "삭제", onclick: async () => {
          if (!confirm(`${md(v.visited_on)} ${v.hospital} 방문 기록을 지울까요? 사진도 함께 지워져요.`)) return;
          try { await api("DELETE", `/api/visits/${v.id}`); toast("지웠어요"); await reload(); openDetail(ep.id); }
          catch (e) { toast(e.message, true); }
        } })));
  }) : [el("div", { class: "empty", text: "아직 병원 방문 기록이 없어요" })]));
  $("#dPhotosBox").hidden = !ep.photo_ids.length;
  $("#dPhotosBox").open = false;
  $("#dPhotosSum").textContent = `약 봉투 사진 모아 보기 (${ep.photo_ids.length}장)`;
  $("#dPhotos").replaceChildren(...ep.photo_ids.map((pid) => thumb(pid, null)));
  $("#dRecover").hidden = !ep.ongoing;
  const sim = $("#dSimilar");
  sim.replaceChildren();
  api("GET", `/api/episodes/${id}/similar`).then((d) => { if (detailId === id) renderSimilar(sim, d, true); }).catch(() => {});
  if (!$("#dlgDetail").open) $("#dlgDetail").showModal();
}
$("#dAddVisit").addEventListener("click", () => openVisit(detailId));
$("#dRecover").addEventListener("click", () => openRecover(detailId));
$("#dEdit").addEventListener("click", () => openEpisode(detailId));
$("#dDelete").addEventListener("click", async () => {
  const ep = findEp(detailId);
  if (!confirm(`'${epLabel(ep)}' 기록과 병원 방문 ${ep.visit_count}건(사진 포함)을 모두 지울까요? 되돌릴 수 없어요.`)) return;
  try { await api("DELETE", `/api/episodes/${detailId}`); $("#dlgDetail").close(); toast("지웠어요"); await reload(); }
  catch (e) { toast(e.message, true); }
});

/* 다른 아이에게도 추가 */
function openCopy(v, ep) {
  $("#cSub").textContent = `${md(v.visited_on)} ${v.hospital} 방문(날짜·병원·구분·진단·메모)을 복사해요. 비용·사진·약은 복사하지 않아요.`;
  $("#cList").replaceChildren(...activeChildren().filter((c) => c.id !== ep.child_id).map((c) => el("button", {
    type: "button", class: "chip", onclick: async () => {
      try {
        const r = await api("POST", `/api/visits/${v.id}/copy`, { child_id: c.id });
        $("#dlgCopy").close();
        toast(r.created_episode ? `${c.name}의 새 아픔으로 만들어 추가했어요` : `${c.name}의 진행 중인 아픔에 추가했어요`);
        await reload();
        if ($("#dlgDetail").open) openDetail(detailId);
      } catch (e) { toast(e.message, true); }
    } }, el("i", { class: "cdot", style: `background:${childColor(c)}` }), c.name)));
  $("#dlgCopy").showModal();
}

/* 증상 관리 */
function drawSymList() {
  $("#symList").replaceChildren(...S.symptoms.map((s) => el("div", { class: "sym-row" + (s.active ? "" : " off") },
    el("span", { text: s.name }),
    el("div", {},
      el("button", { class: "ghost small", type: "button", text: "이름 바꾸기", onclick: async () => {
        const name = prompt("새 이름", s.name);
        if (name === null || !name.trim() || name.trim() === s.name) return;
        try { await api("PATCH", `/api/symptoms/${s.id}`, { name: name.trim() }); await reload(); drawSymList(); }
        catch (e) { $("#symErr").textContent = e.message; }
      } }),
      el("button", { class: "ghost small", type: "button", text: s.active ? "숨기기" : "다시 보이기", onclick: async () => {
        try { await api("PATCH", `/api/symptoms/${s.id}`, { active: !s.active }); await reload(); drawSymList(); }
        catch (e) { $("#symErr").textContent = e.message; }
      } })))));
}
$("#btnSymptoms").addEventListener("click", () => { $("#symErr").textContent = ""; drawSymList(); $("#dlgSymptoms").showModal(); });
$("#symAdd").addEventListener("click", async () => { if (await addSymptom("#symNew", "#symErr")) drawSymList(); });
$("#symNew").addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); $("#symAdd").click(); } });
$("#symNew").addEventListener("input", () => { $("#symErr").textContent = ""; });

/* 설정: 아이 / 호전 안내 기준 */
function drawSettings() {
  $("#setChildren").replaceChildren(...S.children.map((c) => {
    const name = el("input", { value: c.name, maxlength: "20", "aria-label": "이름" });
    const color = el("input", { type: "color", value: childColor(c), "aria-label": "색" });
    const birth = el("input", { type: "date", value: c.birth_date || "", "aria-label": "생년월일" });
    const run = async (body, msg) => {
      try { await api("PATCH", `/api/children/${c.id}`, body); await reload(); drawSettings(); toast(msg); }
      catch (e) { $("#setErr").textContent = e.message; }
    };
    return el("div", { class: "child-row" + (c.archived ? " off" : "") }, name, color, birth,
      el("div", { class: "btns" },
        el("button", { class: "secondary small", type: "button", text: "저장", onclick: () => {
          $("#setErr").textContent = "";
          run({ name: name.value.trim(), birth_date: birth.value || null, color: color.value }, "저장했어요");
        } }),
        el("button", { class: "secondary small", type: "button", text: c.archived ? "다시 보이기" : "보관", onclick: () => {
          if (!c.archived && !confirm(`${c.name}을(를) 보관할까요? 선택 칩에서만 숨겨지고 기록은 그대로 남아요.`)) return;
          run({ archived: !c.archived }, c.archived ? "다시 보이게 했어요" : "보관했어요");
        } })));
  }));
  $("#newChildColor").value = PALETTE[S.children.length % PALETTE.length];
  $("#setDays").value = S.settings.warn_days;
  $("#setVisits").value = S.settings.warn_visits;
}
$("#btnLogout").addEventListener("click", () => {
  const f = el("form", { method: "post", action: "/logout" });
  document.body.append(f); f.submit();
});
$("#btnSettings").addEventListener("click", () => { $("#setErr").textContent = ""; drawSettings(); $("#dlgSettings").showModal(); });
$("#btnAddChild").addEventListener("click", async () => {
  const name = $("#newChildName").value.trim();
  if (!name) { $("#setErr").textContent = "아이 이름을 입력하세요"; return; }
  try {
    await api("POST", "/api/children", { name, birth_date: $("#newChildBirth").value || null, color: $("#newChildColor").value });
    $("#newChildName").value = ""; $("#newChildBirth").value = ""; $("#setErr").textContent = "";
    await reload(); drawSettings(); toast("아이를 추가했어요");
  } catch (e) { $("#setErr").textContent = e.message; }
});
$("#btnSaveSettings").addEventListener("click", async () => {
  try {
    await api("PATCH", "/api/settings", { warn_days: +$("#setDays").value, warn_visits: +$("#setVisits").value });
    $("#setErr").textContent = "";
    await reload(); drawSettings(); toast("기준을 저장했어요");
  } catch (e) { $("#setErr").textContent = e.message; }
});

/* main */
$("#btnNewEpisode").addEventListener("click", () => openEpisode());
$("#period").addEventListener("change", () => { renderStats(); renderTimeline(); });
document.addEventListener("visibilitychange", () => { if (!document.hidden) reload().catch(() => {}); });
reload().catch((e) => toast(e.message, true));
