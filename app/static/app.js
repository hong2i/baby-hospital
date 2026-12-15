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
const RX_STATUS_LABEL = { unknown: "확인 전", taking: "복용 중", finished: "다 먹음", stopped: "중단" };
/* 같은 저장 요청을 두 번 보내도 한 번만 저장되게 하는 번호 (http 에서도 동작하도록 getRandomValues 사용) */
function newRid() {
  const a = new Uint8Array(16);
  crypto.getRandomValues(a);
  return [...a].map((b) => b.toString(16).padStart(2, "0")).join("");
}
/* 현지 시각 'YYYY-MM-DDTHH:MM' */
function nowLocal() {
  const d = new Date();
  d.setMinutes(d.getMinutes() - d.getTimezoneOffset());
  return d.toISOString().slice(0, 16);
}
const atText = (at) => { const d = at.slice(0, 10); return `${d === todayStr() ? "오늘" : md(d)} ${at.slice(11, 16)}`; };
function ago(at) {
  const mins = Math.round((new Date() - new Date(at + ":00")) / 60000); // 기기 현지 시각 기준
  if (mins < 1) return "방금";
  if (mins < 60) return `${mins}분 전`;
  const h = Math.floor(mins / 60), m = mins % 60;
  if (h < 24) return m ? `${h}시간 ${m}분 전` : `${h}시간 전`;
  return `${Math.floor(h / 24)}일 전`;
}
const CONDITION_LABEL = { good: "좋음", fair: "보통", bad: "나쁨" };
const INTAKE_LABEL = { good: "잘 먹음", less: "조금 먹음", poor: "거의 못 먹음" };
const URINE_LABEL = { normal: "평소", less: "적음" };
const tempText = (t) => `${Number(t).toFixed(1)}℃`;
const rxDetail = (p) => [p.dose, p.per_day ? `하루 ${p.per_day}회` : "", p.days ? `${p.days}일` : "", p.timing]
  .filter(Boolean).join(" · ");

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

/* 증상 태그: 처음부터 있던 증상 / 도중에 생긴 증상(+N일째) / 사라진 증상(취소선) */
function symTags(ep) {
  const list = ep.symptoms || ep.symptom_ids.map((id) => ({ id, added_on: null, resolved_on: null }));
  return list.map((sy) => el("span", {
    class: "tag" + (sy.added_on ? " added" : "") + (sy.resolved_on ? " gone" : ""),
    title: sy.added_on ? `${md(sy.added_on)}에 생김` : "처음부터",
    text: symName(sy.id) + (sy.added_on ? ` +${sy.start_day}일째` : "") + (sy.resolved_on ? " · 사라짐" : "") }));
}

/* ---------- render ---------- */
function render() {
  renderChildBar();
  renderWarnings();
  renderPayments();
  renderOngoing();
  renderAppts();
  renderMeds();
  renderRecent();
  renderStats();
  renderTimeline();
}

/* ---------- 예약 진료 ---------- */
const WEEKDAY = ["일", "월", "화", "수", "목", "금", "토"];
const apptWhen = (a) => `${a.on_date === todayStr() ? "오늘 " : ""}${md(a.on_date)}(${WEEKDAY[toDate(a.on_date).getDay()]}) ${a.at_time || "시간 미정"}`;
function renderAppts() {
  const box = $("#appts"), c = curSel();
  const list = (S.appointments || []).filter((a) => a.on_date >= todayStr() && (c === "all" || a.child_id === c));
  box.hidden = !list.length;
  if (!list.length) { box.replaceChildren(); return; }
  box.replaceChildren(el("h2", { text: "다가오는 예약" }), el("div", { class: "ecmp" }, list.map((a) =>
    el("div", { class: "appt-row" },
      el("div", { class: "appt-info" },
        el("div", {}, el("b", { text: apptWhen(a) })),
        el("div", { class: "hint", style: "margin:0" }, showChildTag() ? childTag(a.child_id, true) : null, a.hospital || "병원 미정")),
      el("div", { class: "appt-btns" },
        el("a", { class: "btn-link", href: `/api/appointments/${a.id}.ics`, text: "캘린더에 추가" }),
        el("button", { type: "button", class: "secondary small", text: "수정", onclick: () => openAppt(a) }),
        el("button", { type: "button", class: "danger small", text: "삭제", onclick: async () => {
          if (!confirm(`${apptWhen(a)} 예약을 지울까요?`)) return;
          try { await api("DELETE", `/api/appointments/${a.id}`); toast("지웠어요"); await reload(); }
          catch (e) { toast(e.message, true); }
        } }))))));
}
let apptCtx = null;
function openAppt(a = null) {
  const act = activeChildren();
  const cur = curSel();
  apptCtx = { id: a ? a.id : null, rid: newRid() };
  $("#apTitle").textContent = a ? "예약 수정" : "예약 추가";
  $("#apChild").replaceChildren(...(a ? S.children : act).map((c) => el("option", { value: c.id, text: c.name })));
  $("#apChild").value = String(a ? a.child_id : cur !== "all" ? cur : (act[0] || {}).id);
  $("#apChild").disabled = !!a;
  $("#apChildBox").hidden = act.length <= 1;
  $("#hospitalList").replaceChildren(...S.hospitals.map((h) => el("option", { value: h })));
  $("#apDate").value = a ? a.on_date : "";
  $("#apTime").value = a && a.at_time ? a.at_time : "";
  $("#apHospital").value = a ? a.hospital : "";
  $("#apMemo").value = a ? a.memo : "";
  $("#apErr").textContent = "";
  $("#dlgAppt").showModal();
}
$("#btnNewAppt").addEventListener("click", () => openAppt());
$("#fAppt").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const err = $("#apErr"), btn = $("#apSave");
  const body = { on_date: $("#apDate").value, at_time: $("#apTime").value || null,
    hospital: $("#apHospital").value.trim(), memo: $("#apMemo").value.trim() };
  if (!body.on_date) { err.textContent = "날짜를 입력하세요"; return; }
  btn.disabled = true;
  try {
    if (apptCtx.id) await api("PATCH", `/api/appointments/${apptCtx.id}`, body);
    else await api("POST", "/api/appointments", { ...body, child_id: +$("#apChild").value, request_id: apptCtx.rid });
    $("#dlgAppt").close();
    toast("예약을 저장했어요");
    await reload();
  } catch (e) { err.textContent = e.message; }
  finally { btn.disabled = false; }
});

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
      el("div", { class: "tags-row" }, symTags(ep),
        el("button", { type: "button", class: "tag add-sym", text: "+ 증상", "aria-label": "새로 생긴 증상 추가",
          onclick: () => openAddSym(ep.id) })),
      el("div", { class: "big", text: `병원 ${ep.visit_count}회` }),
      el("div", { class: "hint", text:
        `${md(ep.started_on)}부터 ${ep.days_sick}일째` +
        (ep.hospital_flow.length ? ` · 병원: ${ep.hospital_flow.map((f) => f.hospital).join(" → ")}` : " · 아직 병원 안 감") +
        (last ? ` · 마지막 방문 ${md(last.visited_on)}` : "") }),
      ep.compare && ep.compare.status === "ok"
        ? el("div", { class: "cmp-line", text: `지난 아픔이 나은 뒤 ${ep.compare.gap_days}일 만에 다시 아팠어요 (${md(ep.compare.gap_from)} → ${md(ep.compare.gap_to)})` }) : null,
      obsLines(ep),
      ep.warning_status ? el("div", { class: "warn-line" + (ep.warning ? "" : " soft"), text: ep.warning ? "호전 기록 없음" : ep.warning_message }) : null,
      el("div", { class: "row-btns" },
        el("button", { class: "primary", type: "button", text: "병원 다녀왔어요", onclick: () => openVisit(ep.id) }),
        el("button", { class: "secondary", type: "button", text: "다 나았어요", onclick: () => openRecover(ep.id) })),
      el("div", { class: "row-btns sub-btns" },
        el("button", { class: "secondary small", type: "button", text: "+ 체온·관찰 기록", onclick: () => openObs(ep.id) }),
        el("button", { class: "ghost small", type: "button", text: "자세히 보기", onclick: () => openDetail(ep.id) }))));
  }
}

/* 지금 먹는 약: 보호자가 '복용 중'으로 고른 약 + 처방 일수 안인데 아직 확인 안 한 약 (아이별, 섞지 않음) */
function renderMeds() {
  const box = $("#meds"), cur = curSel();
  const kids = (cur === "all" ? activeChildren() : [childById(cur)]).filter(Boolean)
    .filter((c) => c.medications && (c.medications.taking.length || c.medications.to_check.length));
  box.hidden = !kids.length;
  if (!kids.length) { box.replaceChildren(); return; }
  const setStatus = async (m, status, msg) => {
    try { await api("PATCH", `/api/prescriptions/${m.id}`, { status }); toast(msg); await reload(); }
    catch (e) { toast(e.message, true); }
  };
  const openSrc = (m) => { const ep = findEp(m.episode_id); const v = ep && ep.visits.find((x) => x.id === m.visit_id); if (v) openVisit(ep.id, v); };
  const line = (m) => {
    const range = m.days ? `처방 ${m.days}일 중 ${Math.min(m.day_n, m.days)}일째` : "처방 일수 없음";
    return el("button", { type: "button", class: "med-name", onclick: () => openSrc(m), "aria-label": `${m.name} 방문 기록 열기` },
      el("b", { text: m.name }), el("span", { class: "hint", text: [rxDetail(m), `${md(m.visited_on)} ${m.hospital}`, range].filter(Boolean).join(" · ") }));
  };
  box.replaceChildren(el("h2", { text: "지금 먹는 약" }),
    el("p", { class: "hint", text: "보호자가 확인한 복용 상태예요. 처방 일수 안인데 아직 확인하지 않은 약은 따로 보여 줘요." }),
    ...kids.map((c) => el("div", { class: "card meds" },
      kids.length > 1 || showChildTag() ? el("div", {}, childTag(c.id)) : null,
      c.medications.taking.length ? el("h3", { text: "복용 중" }) : null,
      ...c.medications.taking.map((m) => el("div", { class: "med" }, line(m),
        el("div", { class: "med-btns" },
          el("button", { type: "button", class: "secondary small", text: "다 먹었어요", onclick: () => setStatus(m, "finished", `${m.name}: 다 먹음으로 바꿨어요`) }),
          el("button", { type: "button", class: "ghost small", text: "중단", onclick: () => setStatus(m, "stopped", `${m.name}: 중단으로 바꿨어요`) })))),
      c.medications.to_check.length ? el("h3", { text: "복용 여부 확인 필요" }) : null,
      ...c.medications.to_check.map((m) => el("div", { class: "med" }, line(m),
        el("div", { class: "med-btns" },
          el("button", { type: "button", class: "secondary small", text: "먹고 있어요", onclick: () => setStatus(m, "taking", `${m.name}: 복용 중으로 바꿨어요`) }),
          el("button", { type: "button", class: "ghost small", text: "안 먹어요", onclick: () => setStatus(m, "stopped", `${m.name}: 중단으로 바꿨어요`) })))))));
}

/* 최근 병원 방문 (보이는 아이 기준, 최근 5건) */
function renderRecent() {
  const box = $("#recent");
  const rows = scoped().flatMap((e) => e.visits.map((v) => ({ v, e })))
    .sort((a, b) => (b.v.visited_on + String(b.v.id).padStart(9, "0")).localeCompare(a.v.visited_on + String(a.v.id).padStart(9, "0")))
    .slice(0, 5);
  box.hidden = !rows.length;
  if (!rows.length) { box.replaceChildren(); return; }
  box.replaceChildren(el("h2", { text: "최근 병원 방문" }),
    el("div", { class: "card recent" }, rows.map(({ v, e }) => el("button", { type: "button", class: "recent-row",
      onclick: () => openDetail(e.id), "aria-label": `${md(v.visited_on)} ${v.hospital} 방문, ${epLabel(e)} 기록 열기` },
      el("span", { class: "when", text: md(v.visited_on) }),
      el("span", { class: "what" },
        el("b", { text: v.hospital + (v.kind !== "외래" ? ` (${v.kind})` : "") }),
        el("span", { class: "hint" }, showChildTag() ? childTag(e.child_id, true) : null,
          ` ${epLabel(e)} · ${dayDiff(e.started_on, v.visited_on) + 1}일째` + (v.symptom_status ? ` · ${STATUS_LABEL[v.symptom_status]}` : ""))),
      el("span", { class: "chev", text: "›", "aria-hidden": "true" })))));
}

/* 아픔별 비교: 최근 6건의 아픈 일수와 방문 수를 나란히 (막대 길이는 항목별 최대값 기준) */
function episodeCompareChart(eps) {
  const list = eps.slice().sort((a, b) => (b.started_on + b.id).localeCompare(a.started_on + a.id)).slice(0, 6);
  if (list.length < 2) return null;
  const maxD = Math.max(...list.map((e) => e.days_sick)), maxV = Math.max(1, ...list.map((e) => e.visit_count));
  const bar = (cls, n, max, unit) => el("span", { class: "ebar" },
    el("i", { class: cls, style: `width:${Math.max(4, (n / max) * 100)}%` }), el("em", { text: `${n}${unit}` }));
  return el("div", { class: "ecmp" },
    el("div", { class: "ecmp-legend" }, el("span", {}, el("i", { class: "b-days" }), "아픈 일수"), el("span", {}, el("i", { class: "b-visits" }), "병원 방문")),
    list.map((e) => el("button", { type: "button", class: "ecmp-row", onclick: () => openDetail(e.id),
      "aria-label": `${epLabel(e)} ${md(e.started_on)}, ${e.days_sick}일, 병원 ${e.visit_count}회` },
      el("span", { class: "ecmp-name" }, el("b", { text: epLabel(e) }),
        el("small", { text: `${md(e.started_on)}${e.ongoing ? " · 진행 중" : ""}` })),
      el("span", { class: "ecmp-bars" }, bar("b-days", e.days_sick, maxD, e.ongoing ? "일째" : "일"), bar("b-visits", e.visit_count, maxV, "회")))));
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
    eps.length >= 2 ? el("h3", { text: "아픔별 비교 (최근 6건)" }) : null,
    episodeCompareChart(eps),
    el("h3", { text: "증상별 · 한 번 아플 때 평균 병원 방문" }),
    el("div", { class: "grid" }, rows.length ? rows.map(([sid, r]) => {
      const g = gapOf(sid);
      return el("div", { class: "kpi" },
        el("div", { class: "l", text: `${symName(sid)} · ${r.n}번 아픔` }),
        el("div", { class: "v", text: r.doneVisits.length ? `평균 ${fmt1(avg(r.doneVisits))}회` : "–" }),
        g && g.avg_symptom_days !== null ? el("div", { class: "l", text: `증상이 평균 ${fmt1(g.avg_symptom_days)}일 이어짐 (전체 기간)` }) : null,
        g && g.added_later ? el("div", { class: "l", text: `아픈 도중에 생긴 적 ${g.added_later}번` }) : null,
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
  epCtx = { id, payment, selected: new Set(ep ? ep.symptom_ids : []), childId: cid, rid: newRid() };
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
      else await api("POST", "/api/episodes", { ...body, child_id: epCtx.childId, request_id: epCtx.rid });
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
const rxBlank = () => ({ name: "", dose: "", per_day: "", days: "", timing: "", effect: "unknown", status: "unknown", status_on: null });
function rxSelect(label, map, value, onchange, fmt = (t) => t) {
  const s = el("select", { "aria-label": label, onchange: (e) => onchange(e.target.value) },
    Object.entries(map).map(([k, t]) => el("option", { value: k, text: fmt(t, k) })));
  s.value = value;
  return s;
}
const rxField = (label, input) => el("label", { class: "rx-field" }, el("span", { text: label }), input);
function drawRx() {
  $("#vRx").replaceChildren(...visitCtx.rx.map((r, i) => el("div", { class: "rx-item" + (r.fromText ? " from-text" : "") },
    el("div", { class: "rx-row" },
      el("input", { value: r.name, maxlength: "50", placeholder: "약 이름", "aria-label": "약 이름",
        oninput: (e) => { r.name = e.target.value; r.fromText = false; } }),
      el("button", { class: "ghost", type: "button", text: "✕", "aria-label": `${r.name || "약"} 지우기`,
        onclick: () => { visitCtx.rx.splice(i, 1); drawRx(); } })),
    r.fromText ? el("div", { class: "rx-flag", text: r.unsure ? "글자에서 읽음 · 약 이름을 꼭 확인해 주세요" : "글자에서 읽음 · 확인해 주세요" }) : null,
    el("div", { class: "rx-row2" },
      rxField("1회 양", el("input", { value: r.dose, maxlength: "20", placeholder: "예: 5mL",
        oninput: (e) => { r.dose = e.target.value; } })),
      rxField("하루 횟수", el("input", { value: r.per_day, type: "number", inputmode: "numeric", min: "1", max: "24", placeholder: "3",
        oninput: (e) => { r.per_day = e.target.value; } })),
      rxField("처방 일수", el("input", { value: r.days, type: "number", inputmode: "numeric", min: "0", max: "365", placeholder: "3",
        oninput: (e) => { r.days = e.target.value; } })),
      rxField("복용 시점", el("input", { value: r.timing, maxlength: "30", placeholder: "예: 식후",
        oninput: (e) => { r.timing = e.target.value; } }))),
    el("div", { class: "rx-row2 two" },
      rxSelect("복용 상태", RX_STATUS_LABEL, r.status, (v) => { r.status = v; r.status_on = v === "unknown" ? null : todayStr(); }, (t, k) => k === "unknown" ? "복용 상태: 확인 전" : t),
      rxSelect("약 효과", EFFECT_LABEL, r.effect, (v) => { r.effect = v; }, (t) => t === "모름" ? "효과 모름" : `효과: ${t}`)))));
}

/* 약 봉투 글자 붙여넣기 → 약 후보 (서버는 원문을 저장하지 않는다) */
const rxKey = (n) => n.normalize("NFKC").replace(/[\s-]+/g, "").toLowerCase();
function drawRxFound(cands) {
  const box = $("#vRxFound");
  if (!cands) { box.replaceChildren(); return; }
  if (!cands.length) {
    box.replaceChildren(el("p", { class: "hint", text: "약 이름을 찾지 못했어요. 약 이름이 보이게 다시 복사하거나, 아래 '+ 약 추가'로 직접 입력해 주세요." }));
    return;
  }
  const have = new Set(visitCtx.rx.map((r) => rxKey(r.name)).filter(Boolean));
  const boxes = cands.map((c) => {
    const dup = have.has(rxKey(c.name));
    const cb = el("input", { type: "checkbox", checked: !dup, disabled: dup, "aria-label": c.name });
    return { c, cb, row: el("label", { class: "rx-cand" + (dup ? " dup" : "") }, cb,
      el("span", {}, el("b", { text: c.name }), " ",
        el("span", { class: "hint", text: rxDetail(c) || "복용량·횟수·일수를 직접 확인해 주세요" }),
        dup ? el("span", { class: "badge", text: "이미 있음" }) : !c.known ? el("span", { class: "badge", text: "이름 확인" }) : null)) };
  });
  box.replaceChildren(
    el("p", { class: "hint", text: `약 ${cands.length}개를 찾았어요. 사진과 비교해서 맞는 것만 골라 주세요.` }),
    ...boxes.map((b) => b.row),
    el("button", { type: "button", class: "secondary small", text: "고른 약 추가", onclick: () => {
      const pick = boxes.filter((b) => b.cb.checked && !b.cb.disabled).map((b) => b.c);
      if (!pick.length) { $("#vErr").textContent = "추가할 약을 골라 주세요"; return; }
      for (const c of pick) visitCtx.rx.push({ ...rxBlank(), name: c.name, dose: c.dose || "", per_day: c.per_day ? String(c.per_day) : "",
        days: c.days ? String(c.days) : "", timing: c.timing || "", fromText: true, unsure: !c.known });
      drawRx(); drawRxFound(null);
      $("#vRxPaste").open = false;
      toast(`약 ${pick.length}개를 넣었어요. 확인하고 저장해 주세요`);
    } }));
}
$("#vRxFind").addEventListener("click", async () => {
  const ta = $("#vRxText"), text = ta.value;
  $("#vErr").textContent = "";
  if (!text.trim()) { $("#vErr").textContent = "약 봉투에서 복사한 글자를 붙여 넣어 주세요"; return; }
  const btn = $("#vRxFind");
  btn.disabled = true;
  try {
    const d = await api("POST", "/api/medicines/parse", { text });
    ta.value = ""; // 원문(이름·조제번호 등)을 화면에 남기지 않는다
    drawRxFound(d.candidates);
  } catch (e) { $("#vErr").textContent = e.message; }
  finally { btn.disabled = false; }
});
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
    rx: visit ? visit.prescriptions.map((p) => ({ ...rxBlank(), ...p, days: p.days === null ? "" : String(p.days),
      per_day: p.per_day === null ? "" : String(p.per_day) })) : [],
    rid: newRid(), apptRid: newRid(),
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
  $("#vNextDate").value = ""; $("#vNextTime").value = ""; $("#vNextHospital").value = ""; $("#vNext").open = false;
  $("#vErr").textContent = "";
  $("#vRxText").value = ""; $("#vRxPaste").open = false; drawRxFound(null);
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
$("#vRxAdd").addEventListener("click", () => { visitCtx.rx.push(rxBlank()); drawRx(); });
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
      name: r.name.trim(), days: r.days === "" ? null : Math.floor(+r.days), effect: r.effect,
      dose: r.dose.trim(), per_day: r.per_day === "" ? null : Math.floor(+r.per_day), timing: r.timing.trim(),
      status: r.status, status_on: r.status === "unknown" ? null : r.status_on || null })),
  };
  if (!body.episode_id) { err.textContent = "어떤 아픔인지 고르세요"; return; }
  if (!body.visited_on) { err.textContent = "날짜를 입력하세요"; return; }
  if (!body.hospital) { err.textContent = "병원 이름을 입력하세요"; return; }
  const badRx = body.prescriptions.find((p) => p.per_day !== null && !(p.per_day >= 1 && p.per_day <= 24));
  if (badRx) { err.textContent = `${badRx.name}: 하루 복용 횟수는 1~24 사이로 적어 주세요`; return; }
  const ep = findEp(body.episode_id);
  if (ep && body.visited_on < ep.started_on) { err.textContent = `첫 증상 날짜(${md(ep.started_on)})보다 빠른 날짜예요`; return; }
  const moved = !visitCtx.id || body.visited_on !== visitCtx.origDate || body.episode_id !== visitCtx.origEp;
  if (ep && moved && ep.recovered_on && body.visited_on > ep.recovered_on) {
    err.textContent = `${md(ep.recovered_on)}에 회복으로 기록돼 있어요. 방문 날짜는 회복일 이전이어야 해요`; return;
  }
  const next = { on_date: $("#vNextDate").value, at_time: $("#vNextTime").value || null, hospital: $("#vNextHospital").value.trim() };
  if (!next.on_date && next.at_time) { $("#vNext").open = true; err.textContent = "다음 예약 날짜를 입력하세요"; return; }
  if (next.on_date && next.on_date < body.visited_on) { $("#vNext").open = true; err.textContent = "다음 예약 날짜가 방문 날짜보다 빨라요"; return; }
  const btn = $("#vSave");
  btn.disabled = true;
  try {
    let vid = visitCtx.id, msg;
    if (vid) { await api("PATCH", `/api/visits/${vid}`, body); msg = "수정했어요"; }
    else {
      const r = await api("POST", "/api/visits", { ...body, request_id: visitCtx.rid });
      vid = r.id;
      msg = `저장했어요 · 이번 아픔으로 병원 ${r.episode_visit_count}회째`;
    }
    let failed = 0, lastErr = "";
    for (const p of visitCtx.pending) {
      try { await uploadPhoto(vid, p.blob); } catch (e) { failed++; lastErr = e.message; }
    }
    let apptErr = "";
    if (next.on_date) { // 방문 저장이 끝난 뒤 예약 생성. 실패해도 방문은 유지
      try {
        await api("POST", "/api/appointments", { child_id: ep.child_id, episode_id: body.episode_id, on_date: next.on_date,
          at_time: next.at_time, hospital: next.hospital || body.hospital, request_id: visitCtx.apptRid });
      } catch (e) { apptErr = e.message; }
    }
    $("#dlgVisit").close();
    await reload();
    if (apptErr) toast(`방문은 저장했지만 다음 예약은 저장하지 못했어요 (${apptErr}). '+ 예약 추가'로 다시 넣어 주세요`, true);
    else if (failed) toast(`방문은 저장했지만 사진 ${failed}장을 올리지 못했어요 (${lastErr}). 수정에서 다시 올려 주세요`, true);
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

/* 이전 아픔과 비교 (같은 아이, 통계의 재발 간격과 같은 기준) */
function renderCompare(box, ep) {
  const c = ep.compare;
  if (!c || c.status === "first") { box.replaceChildren(); return; }
  if (c.status === "prev_ongoing") {
    box.replaceChildren(el("h3", { text: "이전 아픔과 비교" }), el("p", { class: "hint", text: "앞선 아픔이 아직 '진행 중'이라 간격을 계산하지 않았어요. 나았다면 '다 나았어요'를 눌러 주세요." }));
    return;
  }
  const p = c.prev, prevLabel = p.symptom_ids.map(symName).join("·") || "아픔";
  const head = c.status === "ok"
    ? `지난 아픔이 나은 뒤 ${c.gap_days}일 만에 다시 아팠어요 (${md(c.gap_from)} → ${md(c.gap_to)})`
    : `이전 아픔(${md(p.recovered_on)} 회복) 기간과 겹쳐서 간격은 계산하지 않았어요`;
  const row = (label, a, b) => el("tr", {}, el("th", { text: label }), el("td", { text: a }), el("td", { text: b }));
  box.replaceChildren(el("h3", { text: "이전 아픔과 비교" }),
    el("p", { class: c.status === "ok" ? "cmp-line" : "hint", text: head }),
    el("table", { class: "cmp" },
      el("thead", {}, el("tr", {}, el("th", { text: "" }), el("th", { text: "이전" }), el("th", { text: "이번" }))),
      el("tbody", {},
        row("증상", prevLabel, epLabel(ep)),
        row("기간", `${md(p.started_on)} ~ ${md(p.recovered_on)}`, rangeText(ep)),
        row("아픈 기간", `${p.days_sick}일`, `${ep.days_sick}일${ep.ongoing ? "째" : ""}`),
        row("병원 방문", `${p.visit_count}회`, `${ep.visit_count}회${ep.ongoing ? " (진행 중)" : ""}`))),
    el("button", { type: "button", class: "ghost small", text: "이전 아픔 열기", onclick: () => openDetail(p.id) }));
}

/* 진행 중 카드의 관찰 요약 (판단 없이 숫자와 시간만) */
function obsLines(ep) {
  const o = ep.obs_summary;
  if (!o || !o.count) return null;
  return el("div", { class: "obs-lines" },
    o.temp_max ? el("div", {}, el("b", { text: "체온 " }),
      `최고 ${tempText(o.temp_max.value)}(${atText(o.temp_max.at)}) · 마지막 ${tempText(o.temp_last.value)}(${atText(o.temp_last.at)})`) : null,
    o.last_meds && o.last_meds.length ? el("div", {}, el("b", { text: "마지막 약 " }),
      o.last_meds.map((m) => `${m.med} ${ago(m.at)}`).join(" · ")) : null);
}

/* ---------- 체온·관찰 기록 ---------- */
let obsCtx = { epId: null, id: null, cond: null, intake: null, urine: null, rid: "" };
function drawObsChips(boxSel, labels, key) {
  $(boxSel).replaceChildren(...Object.entries(labels).map(([k, t]) => el("button", { type: "button", class: "chip",
    "aria-pressed": String(obsCtx[key] === k), text: t,
    onclick: () => { obsCtx[key] = obsCtx[key] === k ? null : k; $("#oErr").textContent = ""; drawObsChips(boxSel, labels, key); } })));
}
const medParts = () => $("#oMed").value.split(",").map((x) => x.trim()).filter(Boolean);
const medKey = (x) => x.replace(/\s+/g, "");
function drawMedPicks() {
  const ep = findEp(obsCtx.epId);
  const now = new Set(medParts().map(medKey));
  const rx = [];
  const seen = new Set();
  for (const v of (ep ? ep.visits : []).slice().reverse())
    for (const p of v.prescriptions) {
      if (p.status === "finished" || p.status === "stopped") continue;
      const label = [p.name, p.dose].filter(Boolean).join(" ");
      if (!seen.has(medKey(label))) { seen.add(medKey(label)); rx.push(label); }
    }
  const home = (S.home_meds || []).filter((x) => !seen.has(medKey(x)));
  home.forEach((x) => seen.add(medKey(x)));
  const recent = (S.recent_obs_meds || []).filter((x) => !seen.has(medKey(x))).slice(0, 6);
  const group = (title, list) => list.length ? el("div", { class: "pick-group" }, el("span", { class: "pick-title", text: title }),
    el("div", { class: "chips" }, list.map((x) => el("button", { type: "button", class: "chip", "aria-pressed": String(now.has(medKey(x))), text: x,
      onclick: () => {
        const parts = medParts();
        const i = parts.findIndex((p) => medKey(p) === medKey(x));
        if (i >= 0) parts.splice(i, 1); else parts.push(x);
        $("#oMed").value = parts.join(", "); $("#oErr").textContent = ""; drawMedPicks();
      } })))) : null;
  $("#oMedPicks").replaceChildren(...[group("이번 처방 약", rx), group("집에 있는 상비약", home), group("최근에 적은 약", recent)].filter(Boolean));
  if (!rx.length && !home.length && !recent.length)
    $("#oMedPicks").replaceChildren(el("p", { class: "hint", text: "⚙ 설정에서 집에 있는 상비약(해열제 등)을 등록해 두면 여기서 바로 고를 수 있어요." }));
}
function openObs(epId, ob = null) {
  const ep = findEp(epId);
  if (!ep) return;
  obsCtx = { epId, id: ob ? ob.id : null, cond: ob ? ob.condition : null, intake: ob ? ob.intake : null,
    urine: ob ? ob.urine : null, rid: newRid() };
  $("#oTitle").textContent = ob ? "체온·관찰 기록 수정" : "체온·관찰 기록";
  $("#oSub").replaceChildren(...[childTag(ep.child_id), ` ${epLabel(ep)} · ${md(ep.started_on)}부터 ${ep.days_sick}일째`].filter(Boolean));
  let at = ob ? ob.observed_at : nowLocal();
  if (!ob && ep.recovered_on && at.slice(0, 10) > ep.recovered_on) at = `${ep.recovered_on}T12:00`;
  $("#oDate").value = at.slice(0, 10); $("#oTime").value = at.slice(11, 16);
  $("#oDate").min = ep.started_on; $("#oDate").max = ep.recovered_on || todayStr();
  $("#oTemp").value = ob && ob.temp_c !== null ? Number(ob.temp_c).toFixed(1) : "";
  $("#oMed").value = ob ? ob.med : "";
  $("#oNote").value = ob ? ob.note : "";
  $("#oMore").open = !!(ob && (ob.condition || ob.intake || ob.urine || ob.note));
  $("#oDel").hidden = !ob;
  $("#oErr").textContent = "";
  drawObsChips("#oCond", CONDITION_LABEL, "cond"); drawObsChips("#oIntake", INTAKE_LABEL, "intake"); drawObsChips("#oUrine", URINE_LABEL, "urine");
  drawMedPicks();
  if ($("#dlgDetail").open) $("#dlgDetail").close();
  $("#dlgObs").showModal();
  if (!ob) $("#oTemp").focus();
}
$("#oMed").addEventListener("input", () => { $("#oErr").textContent = ""; drawMedPicks(); });
for (const id of ["#oDate", "#oTime", "#oTemp", "#oNote"]) $(id).addEventListener("input", () => { $("#oErr").textContent = ""; });
$("#fObs").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const err = $("#oErr"), ep = findEp(obsCtx.epId);
  const d = $("#oDate").value, t = $("#oTime").value;
  if (!d || !t) { err.textContent = "날짜와 시각을 골라 주세요"; return; }
  const tv = $("#oTemp").value.trim().replace(",", ".");
  const temp = tv === "" ? null : Number(tv);
  if (temp !== null && !(temp >= 34 && temp <= 43)) { err.textContent = "체온은 34.0~43.0℃ 사이로 적어 주세요 (예: 37.5)"; return; }
  const body = { observed_at: `${d}T${t}`, temp_c: temp, med: medParts().join(", "), condition: obsCtx.cond,
    intake: obsCtx.intake, urine: obsCtx.urine, note: $("#oNote").value.trim() };
  if (body.temp_c === null && !body.med && !body.condition && !body.intake && !body.urine && !body.note) {
    err.textContent = "체온, 먹인 약, 상태, 메모 중 하나는 적어 주세요"; return;
  }
  if (d < ep.started_on) { err.textContent = `첫 증상일(${md(ep.started_on)}) 이후로 골라 주세요`; return; }
  if (body.med.length > 50) { err.textContent = "먹인 약은 50자 이하로 적어 주세요"; return; }
  const btn = $("#oSave"); btn.disabled = true;
  try {
    if (obsCtx.id) await api("PATCH", `/api/observations/${obsCtx.id}`, body);
    else await api("POST", `/api/episodes/${ep.id}/observations`, { ...body, request_id: obsCtx.rid });
    $("#dlgObs").close();
    toast(temp !== null ? `${tempText(temp)} 기록했어요` : "기록했어요");
    await reload();
  } catch (e) { err.textContent = e.message; }
  finally { btn.disabled = false; }
});
$("#oDel").addEventListener("click", async () => {
  if (!obsCtx.id || !confirm("이 관찰 기록을 지울까요?")) return;
  try { await api("DELETE", `/api/observations/${obsCtx.id}`); $("#dlgObs").close(); toast("지웠어요"); await reload(); openDetail(obsCtx.epId); }
  catch (e) { $("#oErr").textContent = e.message; }
});

/* 체온 그래프 (SVG, 판단 없이 값만). x = 첫 증상일 0시 ~ 회복일 24시(진행 중이면 지금) */
const SVGNS = "http://www.w3.org/2000/svg";
function svg(tag, attrs = {}, ...kids) {
  const n = document.createElementNS(SVGNS, tag);
  for (const [k, v] of Object.entries(attrs)) if (v !== null && v !== undefined) n.setAttribute(k, v);
  for (const c of kids.flat()) if (c) n.append(c);
  return n;
}
function tempChart(ep) {
  const pts = ep.observations.filter((o) => o.temp_c !== null);
  const meds = ep.observations.filter((o) => o.med);
  if (!pts.length && !meds.length) return null;
  const W = 340, H = 150, L = 34, R = 8, T = 10, B = 24;
  const t0 = new Date(ep.started_on + "T00:00:00").getTime();
  const t1 = ep.recovered_on ? new Date(ep.recovered_on + "T00:00:00").getTime() + 864e5 : Math.max(Date.now(), t0 + 864e5);
  const temps = pts.map((o) => o.temp_c);
  const lo = Math.min(36, ...temps.map((t) => Math.floor(t - 0.3))), hi = Math.max(39, ...temps.map((t) => Math.ceil(t + 0.3)));
  const x = (at) => L + ((new Date(at + ":00").getTime() - t0) / (t1 - t0)) * (W - L - R);
  const y = (t) => T + (1 - (t - lo) / (hi - lo)) * (H - T - B);
  const css = getComputedStyle(document.documentElement);
  const c = (v) => css.getPropertyValue(v).trim() || "#888";
  const g = [];
  for (let t = lo; t <= hi; t++) {
    g.push(svg("line", { x1: L, x2: W - R, y1: y(t), y2: y(t), stroke: c("--line"), "stroke-width": 1 }));
    g.push(svg("text", { x: L - 4, y: y(t) + 4, "text-anchor": "end", "font-size": 10, fill: c("--sub") }, document.createTextNode(`${t}℃`)));
  }
  const days = Math.round((t1 - t0) / 864e5);
  const step = Math.max(1, Math.ceil(days / 7));
  for (let i = 0; i < days; i += step) {
    const xx = L + (i / days) * (W - L - R);
    g.push(svg("text", { x: xx + 2, y: H - 8, "font-size": 10, fill: c("--sub") }, document.createTextNode(`${i + 1}일`)));
  }
  const line = pts.length > 1 ? svg("polyline", { points: pts.map((o) => `${x(o.observed_at)},${y(o.temp_c)}`).join(" "),
    fill: "none", stroke: c("--accent"), "stroke-width": 2, "stroke-linejoin": "round" }) : null;
  const dots = pts.map((o) => svg("circle", { cx: x(o.observed_at), cy: y(o.temp_c), r: 3.5, fill: c("--accent") },
    svg("title", {}, document.createTextNode(`${atText(o.observed_at)} ${tempText(o.temp_c)}`))));
  const medMarks = meds.map((o) => svg("path", { d: `M${x(o.observed_at)} ${H - B + 2} l-4 7 h8 z`, fill: "#e0912f" },
    svg("title", {}, document.createTextNode(`${atText(o.observed_at)} ${o.med}`))));
  const top = pts.length ? pts.reduce((a, b) => (b.temp_c > a.temp_c ? b : a)) : null;
  const topLabel = top ? svg("text", { x: Math.min(x(top.observed_at), W - R - 30), y: y(top.temp_c) - 6, "font-size": 10, fill: c("--text") },
    document.createTextNode(tempText(top.temp_c))) : null;
  return el("div", { class: "temp-chart" },
    svg("svg", { viewBox: `0 0 ${W} ${H}`, width: "100%", role: "img",
      "aria-label": `체온 기록 ${pts.length}개${top ? `, 최고 ${tempText(top.temp_c)}` : ""}, 약 ${meds.length}번` }, g, line, dots, medMarks, topLabel),
    el("div", { class: "chart-legend" }, el("span", {}, el("i", { class: "lg-temp" }), "체온"), el("span", {}, el("i", { class: "lg-med" }), "먹인 약")));
}
function renderObs(box, ep) {
  const list = ep.observations.slice().reverse();
  const tags = (o) => [o.temp_c !== null ? tempText(o.temp_c) : "", o.med ? `약: ${o.med}` : "",
    o.condition ? `상태 ${CONDITION_LABEL[o.condition]}` : "", o.intake ? INTAKE_LABEL[o.intake] : "",
    o.urine ? `소변 ${URINE_LABEL[o.urine]}` : "", o.note].filter(Boolean).join(" · ");
  box.replaceChildren(...[el("h3", { text: "체온·관찰 기록" }),
    list.length ? tempChart(ep) : el("p", { class: "hint", text: "체온, 먹인 약, 먹는 양 같은 걸 시간과 함께 남기면 경과를 비교하기 쉬워요. 모두 선택 사항이에요." }),
    list.length ? el("div", { class: "obs-list" }, list.slice(0, 30).map((o) => el("button", { type: "button", class: "obs-row",
      onclick: () => openObs(ep.id, o), "aria-label": `${atText(o.observed_at)} 기록 수정` },
      el("span", { class: "when", text: atText(o.observed_at) }), el("span", { text: tags(o) })))) : null,
    list.length > 30 ? el("p", { class: "hint", text: `최근 30개만 보여요. 전체는 '관찰 기록 CSV'로 내려받을 수 있어요.` }) : null,
    el("button", { type: "button", class: "secondary small", text: "+ 체온·관찰 기록", onclick: () => openObs(ep.id) })].filter(Boolean));
}

/* 의사에게 보여 줄 요약 (화면에 띄우거나 복사) */
function doctorSummary(ep) {
  const lines = [];
  lines.push(`[${childName(ep.child_id)}] ${epLabel(ep)} — ${md(ep.started_on)}부터 ${ep.days_sick}일${ep.ongoing ? "째 (진행 중)" : ` (${md(ep.recovered_on)} 회복)`}`);
  lines.push("", "■ 증상 경과");
  for (const sy of ep.symptoms || []) {
    const st = sy.added_on ? `${sy.start_day}일째(${md(sy.from)})부터` : "처음부터";
    const en = sy.resolved_on ? `${md(sy.resolved_on)}까지 ${sy.days}일` : sy.ongoing ? "지금까지 계속" : `회복까지 ${sy.days}일`;
    lines.push(`- ${symName(sy.id)}: ${st}, ${en}`);
  }
  const o = ep.obs_summary || {};
  if (o.daily_max && o.daily_max.length) {
    lines.push("", "■ 날짜별 최고 체온");
    lines.push(o.daily_max.map((d) => `${md(d.date)}(${dayDiff(ep.started_on, d.date) + 1}일째) ${tempText(d.max)}`).join(" / "));
  }
  if (ep.visits.length) {
    lines.push("", "■ 병원 방문");
    for (const v of ep.visits) lines.push(`- ${md(v.visited_on)} ${v.hospital}${v.kind !== "외래" ? `(${v.kind})` : ""}` +
      [v.diagnosis ? ` 진단: ${v.diagnosis}` : "", v.symptom_status ? ` / 다녀온 뒤 ${STATUS_LABEL[v.symptom_status]}` : ""].join(""));
  }
  if (ep.prescriptions.length) {
    lines.push("", "■ 처방 약");
    for (const p of ep.prescriptions) {
      const v = ep.visits.find((x) => x.id === p.visit_id);
      lines.push(`- ${v ? md(v.visited_on) + " " : ""}${p.name}${rxDetail(p) ? ` (${rxDetail(p)})` : ""}` +
        `${p.effect !== "unknown" ? ` · 효과 ${EFFECT_LABEL[p.effect]}` : ""}${p.status !== "unknown" ? ` · ${RX_STATUS_LABEL[p.status]}` : ""}`);
    }
  }
  const recent = ep.observations.slice(-6).reverse();
  if (recent.length) {
    lines.push("", "■ 최근 관찰 기록");
    for (const ob of recent) lines.push(`- ${atText(ob.observed_at)} ` + [ob.temp_c !== null ? tempText(ob.temp_c) : "", ob.med ? `약 ${ob.med}` : "",
      ob.condition ? `상태 ${CONDITION_LABEL[ob.condition]}` : "", ob.intake ? INTAKE_LABEL[ob.intake] : "", ob.urine ? `소변 ${URINE_LABEL[ob.urine]}` : "", ob.note]
      .filter(Boolean).join(", "));
  }
  if (ep.note) lines.push("", `메모: ${ep.note}`);
  return lines.join("\n");
}
function openSummary(ep) {
  $("#sumText").value = doctorSummary(ep);
  $("#sumMsg").textContent = "";
  if ($("#dlgDetail").open) $("#dlgDetail").close();
  $("#dlgSummary").showModal();
}
$("#sumCopy").addEventListener("click", async () => {
  const ta = $("#sumText");
  try {
    if (navigator.clipboard && window.isSecureContext) await navigator.clipboard.writeText(ta.value);
    else { ta.focus(); ta.select(); if (!document.execCommand("copy")) throw new Error(); }
    $("#sumMsg").textContent = "복사했어요. 메신저나 메모에 붙여 넣을 수 있어요.";
  } catch { ta.focus(); ta.select(); $("#sumMsg").textContent = "자동 복사가 안 돼요. 글자가 선택됐으니 길게 눌러 '복사'해 주세요."; }
});

/* 증상 경과: 증상마다 생긴 날~사라진 날(또는 회복일·오늘)을 아픈 기간 축 위에 막대로, 병원 방문은 아래 점으로 */
function renderSymTrack(box, ep) {
  const list = ep.symptoms || [];
  const span = Math.max(ep.days_sick, 1);
  const pct = (d) => `${Math.min(100, Math.max(0, (d / span) * 100))}%`;
  const err = el("p", { class: "err", role: "alert" });
  const patch = async (sy, body) => {
    try { await api("PATCH", `/api/episodes/${ep.id}/symptoms/${sy.id}`, body); await reload(); openDetail(ep.id); }
    catch (e) { err.textContent = e.message; }
  };
  const row = (sy) => {
    const startTxt = sy.added_on ? `${sy.start_day}일째(${md(sy.from)})에 생김` : "처음부터";
    const endTxt = sy.resolved_on ? `${md(sy.resolved_on)} 사라짐 · ${sy.days}일`
      : sy.ongoing ? `${sy.days}일째 계속` : `회복(${md(sy.to)})까지 ${sy.days}일`;
    const edit = el("div", { class: "sym-edit", hidden: true },
      el("label", {}, "생긴 날", el("input", { type: "date", value: sy.from, min: ep.started_on, max: ep.recovered_on || todayStr() })),
      el("label", {}, "사라진 날", el("input", { type: "date", value: sy.resolved_on || "", min: ep.started_on, max: ep.recovered_on || todayStr() })),
      el("div", { class: "row-btns" },
        el("button", { type: "button", class: "primary small", text: "저장", onclick: () => {
          const [a, r] = edit.querySelectorAll("input");
          if (r.value && r.value < a.value) { err.textContent = "사라진 날은 생긴 날 이후여야 해요"; return; }
          patch(sy, { added_on: a.value || null, resolved_on: r.value || null });
        } }),
        el("button", { type: "button", class: "secondary small", text: "취소", onclick: () => { edit.hidden = true; } })));
    return el("div", { class: "sym-track" },
      el("div", { class: "sym-head" },
        el("span", { class: "tag" + (sy.added_on ? " added" : "") + (sy.resolved_on ? " gone" : ""), text: symName(sy.id) }),
        el("span", { class: "hint", text: `${startTxt} · ${endTxt}` })),
      el("div", { class: "sym-bar", "aria-hidden": "true" },
        el("i", { class: sy.ongoing ? "live" : "", style: `left:${pct(sy.start_day - 1)};width:${pct(sy.days)}` })),
      el("div", { class: "sym-ops" },
        ep.ongoing && !sy.resolved_on ? el("button", { type: "button", class: "secondary small", text: "이 증상은 사라졌어요",
          onclick: () => patch(sy, { resolved_on: todayStr() }) }) : null,
        el("button", { type: "button", class: "ghost small", text: "날짜 고치기", onclick: () => { edit.hidden = !edit.hidden; } })),
      edit);
  };
  const axis = el("div", { class: "sym-track axis" },
    el("div", { class: "sym-head" }, el("span", { class: "hint", text: `병원 방문 (1일째 ${md(ep.started_on)} ~ ${ep.recovered_on ? `${span}일째 ${md(ep.recovered_on)}` : `오늘 ${span}일째`})` })),
    el("div", { class: "sym-bar visits", "aria-hidden": "true" },
      ep.visits.map((v) => el("b", { class: v.kind !== "외래" ? "er" : "", style: `left:${pct(dayDiff(ep.started_on, v.visited_on) + 0.5)}` }))));
  box.replaceChildren(...[el("h3", { text: "증상 경과" }),
    el("p", { class: "hint", text: "증상마다 언제 생기고 언제 사라졌는지 기록해 두면, 다음에 아플 때 비교할 수 있어요." }),
    ...list.map(row), ep.visits.length ? axis : null, err,
    el("button", { type: "button", class: "secondary small", text: "+ 새로 생긴 증상 추가", onclick: () => openAddSym(ep.id) })].filter(Boolean));
}

/* 아픈 도중 새로 생긴 증상 추가 */
let addSymCtx = { id: null, selected: new Set() };
function drawAddSymChips() {
  const ep = findEp(addSymCtx.id);
  const have = new Set(ep ? ep.symptom_ids : []);
  const list = S.symptoms.filter((x) => x.active && !have.has(x.id));
  $("#asChips").replaceChildren(...(list.length ? list.map((x) => el("button", { type: "button", class: "chip",
    "aria-pressed": String(addSymCtx.selected.has(x.id)), text: x.name,
    onclick: () => { addSymCtx.selected.has(x.id) ? addSymCtx.selected.delete(x.id) : addSymCtx.selected.add(x.id); $("#asErr").textContent = ""; drawAddSymChips(); } }))
    : [el("p", { class: "hint", text: "추가할 수 있는 증상이 없어요. 아래에서 새 증상을 만들어 주세요." })]));
}
function openAddSym(id) {
  const ep = findEp(id);
  if (!ep) return;
  addSymCtx = { id, selected: new Set() };
  $("#asSub").replaceChildren(...[childTag(ep.child_id), ` ${epLabel(ep)} · ${md(ep.started_on)}부터 ${ep.days_sick}일째`].filter(Boolean));
  $("#asDate").value = ep.recovered_on && ep.recovered_on < todayStr() ? ep.recovered_on : todayStr();
  $("#asDate").min = ep.started_on;
  $("#asDate").max = ep.recovered_on || todayStr();
  $("#asNew").value = ""; $("#asErr").textContent = "";
  drawAddSymChips();
  if ($("#dlgDetail").open) $("#dlgDetail").close();
  $("#dlgAddSym").showModal();
}
$("#asNewBtn").addEventListener("click", async () => {
  const s = await addSymptom("#asNew", "#asErr");
  if (s) { addSymCtx.selected.add(s.id); drawAddSymChips(); }
});
$("#asNew").addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); $("#asNewBtn").click(); } });
$("#fAddSym").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const ep = findEp(addSymCtx.id), d = $("#asDate").value, err = $("#asErr");
  if (!addSymCtx.selected.size) { err.textContent = "새로 생긴 증상을 골라 주세요"; return; }
  if (!d) { err.textContent = "생긴 날짜를 골라 주세요"; return; }
  if (d < ep.started_on) { err.textContent = `첫 증상일(${md(ep.started_on)}) 이후 날짜를 골라 주세요`; return; }
  const btn = $("#asSave"); btn.disabled = true;
  const names = [];
  try {
    for (const sid of addSymCtx.selected) {
      await api("POST", `/api/episodes/${ep.id}/symptoms`, { symptom_id: sid, added_on: d });
      names.push(symName(sid));
    }
    $("#dlgAddSym").close();
    toast(`${names.join("·")} 추가했어요 (${dayDiff(ep.started_on, d) + 1}일째부터)`);
    await reload();
    openDetail(ep.id);
  } catch (e) {
    err.textContent = names.length ? `${names.join("·")}만 추가됐어요. ${e.message}` : e.message;
    await reload().catch(() => {});
  } finally { btn.disabled = false; }
});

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
  renderSymTrack($("#dSymTrack"), ep);
  renderObs($("#dObs"), ep);
  renderCompare($("#dCompare"), ep);
  $("#dRx").replaceChildren(...(ep.prescriptions.length ? [el("h3", { text: "처방받은 약" }),
    ...ep.prescriptions.map((p) => {
      const v = ep.visits.find((x) => x.id === p.visit_id);
      return el("div", { class: p.effect === "worked" ? "rx-ok" : p.effect === "not_worked" ? "rx-no" : "rx-list",
        text: [`${v ? md(v.visited_on) : ""} ${p.name}`, rxDetail(p), `효과 ${EFFECT_LABEL[p.effect]}`,
          p.status !== "unknown" ? RX_STATUS_LABEL[p.status] + (p.status_on ? `(${md(p.status_on)})` : "") : ""].filter(Boolean).join(" · ") });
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
$("#dSummary").addEventListener("click", () => openSummary(findEp(detailId)));
$("#dRecover").addEventListener("click", () => openRecover(detailId));
$("#dEdit").addEventListener("click", () => openEpisode(detailId));
$("#dDelete").addEventListener("click", async () => {
  const ep = findEp(detailId);
  if (!confirm(`'${epLabel(ep)}' 기록과 병원 방문 ${ep.visit_count}건(사진 포함)을 모두 지울까요? 되돌릴 수 없어요.`)) return;
  try { await api("DELETE", `/api/episodes/${detailId}`); $("#dlgDetail").close(); toast("지웠어요"); await reload(); }
  catch (e) { toast(e.message, true); }
});

/* 다른 아이에게도 추가 */
let copyRid = "";
function openCopy(v, ep) {
  copyRid = newRid();
  $("#cSub").textContent = `${md(v.visited_on)} ${v.hospital} 방문(날짜·병원·구분·진단·메모)을 복사해요. 비용·사진·약은 복사하지 않아요.`;
  $("#cList").replaceChildren(...activeChildren().filter((c) => c.id !== ep.child_id).map((c) => el("button", {
    type: "button", class: "chip", onclick: async () => {
      try {
        const r = await api("POST", `/api/visits/${v.id}/copy`, { child_id: c.id, request_id: copyRid });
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
  drawHomeMeds();
  $("#setDays").value = S.settings.warn_days;
  $("#setVisits").value = S.settings.warn_visits;
}
/* 집에 있는 상비약 */
async function saveHomeMeds(items, msg) {
  try { await api("PATCH", "/api/home-meds", { items }); await reload(); drawHomeMeds(); toast(msg); }
  catch (e) { $("#setErr").textContent = e.message; }
}
function drawHomeMeds() {
  const list = S.home_meds || [];
  $("#homeMeds").replaceChildren(...(list.length ? list.map((m, i) => el("div", { class: "sym-row" }, el("span", { text: m }),
    el("button", { type: "button", class: "ghost small", text: "빼기", onclick: () => {
      const next = list.slice(); next.splice(i, 1); saveHomeMeds(next, "뺐어요");
    } }))) : [el("p", { class: "hint", text: "등록한 상비약이 없어요." })]));
}
$("#homeMedAdd").addEventListener("click", () => {
  const v = $("#homeMedNew").value.trim();
  if (!v) { $("#setErr").textContent = "상비약 이름을 입력하세요"; return; }
  $("#homeMedNew").value = ""; $("#setErr").textContent = "";
  saveHomeMeds([...(S.home_meds || []), v], "추가했어요");
});
$("#homeMedNew").addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); $("#homeMedAdd").click(); } });

$("#btnLogout").addEventListener("click", () => {
  const f = el("form", { method: "post", action: "/logout" });
  document.body.append(f); f.submit();
});
$("#btnSettings").addEventListener("click", () => { $("#setErr").textContent = ""; drawSettings(); $("#dlgSettings").showModal(); });
let childRid = newRid();
$("#btnAddChild").addEventListener("click", async () => {
  const name = $("#newChildName").value.trim();
  if (!name) { $("#setErr").textContent = "아이 이름을 입력하세요"; return; }
  try {
    await api("POST", "/api/children", { name, birth_date: $("#newChildBirth").value || null, color: $("#newChildColor").value, request_id: childRid });
    childRid = newRid();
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
const STATS_KEY = "babycare.statsOpen";
function applyStatsOpen(open) {
  $("#statsBody").hidden = !open;
  $("#statsToggle").textContent = open ? "접기" : "펼치기";
  $("#statsToggle").setAttribute("aria-expanded", String(open));
}
let statsOpen = true;
try { statsOpen = localStorage.getItem(STATS_KEY) !== "0"; } catch { /* 저장소 사용 불가 */ }
applyStatsOpen(statsOpen);
$("#statsToggle").addEventListener("click", () => {
  statsOpen = !statsOpen; applyStatsOpen(statsOpen);
  try { localStorage.setItem(STATS_KEY, statsOpen ? "1" : "0"); } catch { /* 무시 */ }
});
$("#period").addEventListener("change", () => { renderStats(); renderTimeline(); });
document.addEventListener("visibilitychange", () => { if (!document.hidden) reload().catch(() => {}); });
reload().catch((e) => toast(e.message, true));
