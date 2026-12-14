"use strict";

const $ = (s) => document.querySelector(s);
const S = { symptoms: [], episodes: [], hospitals: [], pending_payments: [] };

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

/* ---------- derived ---------- */
const symName = (id) => (S.symptoms.find((s) => s.id === id) || {}).name || "?";
const epLabel = (ep) => ep.symptom_ids.map(symName).join("·") || "아픔";
function epInfo(ep) {
  const end = ep.recovered_on || todayStr();
  return { end, days: dayDiff(ep.started_on, end) + 1, ongoing: !ep.recovered_on };
}
function inPeriod(ep) {
  const p = $("#period").value;
  if (p === "all") return true;
  const t = todayStr();
  const end = ep.recovered_on || t;
  if (p === "year") return end.slice(0, 4) === t.slice(0, 4) || ep.started_on.slice(0, 4) === t.slice(0, 4);
  const from = toDate(t); from.setFullYear(from.getFullYear() - 1);
  return toDate(end) >= from;
}
const findEp = (id) => S.episodes.find((e) => e.id === id);

/* ---------- render ---------- */
function render() {
  renderPayments();
  renderOngoing();
  renderStats();
  renderTimeline();
}

function renderOngoing() {
  const box = $("#ongoing");
  box.replaceChildren();
  const live = S.episodes.filter((e) => !e.recovered_on);
  if (!live.length) {
    box.append(el("div", { class: "card" },
      el("div", { text: "지금 아픈 기록이 없어요" }),
      el("div", { class: "hint", text: "아프기 시작하면 아래 버튼으로 기록을 시작하세요." })));
    return;
  }
  for (const ep of live) {
    const info = epInfo(ep);
    const last = ep.visits[ep.visits.length - 1];
    box.append(el("div", { class: "card live" },
      el("div", {}, ep.symptom_ids.map((id) => el("span", { class: "tag", text: symName(id) }))),
      el("div", { class: "big", text: `병원 ${ep.visits.length}회` }),
      el("div", { class: "hint", text:
        `${md(ep.started_on)}부터 ${info.days}일째` + (last ? ` · 마지막 방문 ${md(last.visited_on)} ${last.hospital}` : " · 아직 병원 안 감") }),
      el("div", { class: "row-btns" },
        el("button", { class: "primary", type: "button", text: "병원 다녀왔어요", onclick: () => openVisit(ep.id) }),
        el("button", { class: "secondary", type: "button", text: "다 나았어요", onclick: () => openRecover(ep.id) })),
      el("button", { class: "ghost small", type: "button", text: "자세히 보기", onclick: () => openDetail(ep.id) })));
  }
}

function renderStats() {
  const eps = S.episodes.filter(inPeriod);
  const visits = eps.flatMap((e) => e.visits);
  const done = eps.filter((e) => e.recovered_on);
  const er = visits.filter((v) => v.kind !== "외래").length;
  const cost = visits.reduce((s, v) => s + (v.cost || 0), 0);
  const kpis = [
    ["아픈 횟수", `${eps.length}번`],
    ["한 번 아플 때 평균 병원", eps.length ? `${fmt1(avg(eps.map((e) => e.visits.length)))}회` : "–"],
    ["평균 아픈 기간", done.length ? `${fmt1(avg(done.map((e) => epInfo(e).days)))}일` : "–"],
    ["병원 방문 합계", `${visits.length}회` + (er ? ` (응급·입원 ${er})` : "")],
    ["본인부담 합계", cost ? won(cost) : "–"],
  ];
  $("#kpis").replaceChildren(...kpis.map(([l, v]) =>
    el("div", { class: "kpi" }, el("div", { class: "l", text: l }), el("div", { class: "v", text: v }))));

  const by = new Map();
  for (const e of eps) for (const sid of e.symptom_ids) {
    if (!by.has(sid)) by.set(sid, []);
    by.get(sid).push(e.visits.length);
  }
  const rows = [...by.entries()].sort((a, b) => b[1].length - a[1].length);
  $("#bySymptom").replaceChildren(...(rows.length ? rows.map(([sid, arr]) =>
    el("div", { class: "kpi" },
      el("div", { class: "l", text: `${symName(sid)} · ${arr.length}번 아픔` }),
      el("div", { class: "v", text: `평균 ${fmt1(avg(arr))}회` }))) :
    [el("div", { class: "empty", text: "아직 기록이 없어요" })]));
}

function renderTimeline() {
  const box = $("#timeline");
  const eps = S.episodes.filter(inPeriod);
  if (!eps.length) { box.replaceChildren(el("div", { class: "empty", text: "이 기간에는 기록이 없어요" })); return; }
  const scale = Math.max(14, ...eps.map((e) => epInfo(e).days));
  box.replaceChildren(...eps.map((ep) => {
    const info = epInfo(ep);
    const bar = el("div", { class: "bar", "aria-hidden": "true" },
      el("div", { class: "trk", style: `width:${(info.days / scale) * 100}%` }),
      ep.visits.map((v) => el("div", {
        class: "dot" + (v.kind !== "외래" ? " er" : ""),
        style: `left:${((dayDiff(ep.started_on, v.visited_on) + 0.5) / scale) * 100}%`,
      })));
    return el("button", { class: "tl-row", type: "button", onclick: () => openDetail(ep.id),
      "aria-label": `${epLabel(ep)}, ${md(ep.started_on)}부터 ${info.days}일, 병원 ${ep.visits.length}회` },
      el("div", {},
        el("div", { class: "tl-name" }, epLabel(ep), info.ongoing ? el("span", { class: "pill-live", text: "진행 중" }) : null),
        el("div", { class: "tl-meta", text: `${md(ep.started_on)} ~ ${ep.recovered_on ? md(ep.recovered_on) : "지금"} · ${info.days}일` })),
      bar,
      el("div", { class: "cnt" }, String(ep.visits.length), el("small", { text: "회" })));
  }));
}

/* ---------- payments inbox ---------- */
function renderPayments() {
  const sec = $("#payments"), list = $("#payList");
  const pays = S.pending_payments || [];
  sec.hidden = !pays.length;
  $("#payCount").textContent = pays.length ? String(pays.length) : "";
  list.replaceChildren(...pays.map((p) => {
    const sel = el("select", { "aria-label": "어디에 반영할지" });
    const sameDay = S.episodes.flatMap((e) => e.visits.map((v) => ({ v, e }))).filter((x) => x.v.visited_on === p.paid_on);
    for (const { v, e } of sameDay)
      sel.append(el("option", { value: `visit:${v.id}`, text: `${md(v.visited_on)} ${v.hospital} 방문 비용에 ${p.is_cancel ? "차감" : "합산"} (${epLabel(e)})` }));
    if (!p.is_cancel) {
      for (const e of S.episodes.filter((e) => e.started_on <= p.paid_on).slice(0, 8))
        sel.append(el("option", { value: `ep:${e.id}`, text: `새 방문으로: ${epLabel(e)} (${md(e.started_on)}~${e.recovered_on ? md(e.recovered_on) : ""})` }));
      sel.append(el("option", { value: "new", text: "새로 아프기 시작으로 등록" }));
    }
    const apply = el("button", { class: "primary small", type: "button", text: "반영", onclick: async () => {
      const val = sel.value;
      if (!val) { toast("반영할 곳이 없어요. 무시하거나 방문을 먼저 추가하세요", true); return; }
      if (val === "new") { openEpisode(null, p); return; }
      const [k, id] = val.split(":");
      try {
        await api("POST", `/api/payments/${p.id}/link`, k === "visit" ? { visit_id: +id } : { episode_id: +id });
        toast("반영했어요"); await reload();
      } catch (e) { toast(e.message, true); }
    }});
    const ignore = el("button", { class: "secondary small", type: "button", text: "무시", onclick: async () => {
      try { await api("POST", `/api/payments/${p.id}/ignore`, {}); toast("무시했어요"); await reload(); }
      catch (e) { toast(e.message, true); }
    }});
    return el("div", { class: "pay" },
      el("div", {}, el("b", { text: p.merchant || "(가맹점 모름)" }), " ",
        el("span", { class: "amt", text: (p.is_cancel ? "-" : "") + won(p.amount) })),
      el("div", { class: "hint", text: `${md(p.paid_on)} · ${p.category}${p.is_cancel ? " · 결제 취소" : ""}` }),
      sel.options.length ? sel : el("div", { class: "hint", text: "같은 날 방문 기록이 없어요." }),
      el("div", { class: "row-btns" }, sel.options.length ? apply : null, ignore));
  }));
}

/* ---------- dialogs ---------- */
for (const d of document.querySelectorAll("dialog")) {
  d.addEventListener("click", (ev) => {
    if (ev.target.closest("[data-close]")) d.close();
    else if (ev.target === d) d.close(); // 바깥 영역 탭
  });
}

/* 새 아픔 / 수정 / 결제→새 아픔 */
let epCtx = { id: null, payment: null, selected: new Set() };
function drawChips() {
  const box = $("#epChips");
  const show = S.symptoms.filter((s) => s.active || epCtx.selected.has(s.id));
  box.replaceChildren(...show.map((s) => el("button", {
    type: "button", class: "chip", "aria-pressed": String(epCtx.selected.has(s.id)), text: s.name,
    onclick: () => { epCtx.selected.has(s.id) ? epCtx.selected.delete(s.id) : epCtx.selected.add(s.id); $("#epErr").textContent = ""; drawChips(); },
  })));
}
function openEpisode(id = null, payment = null) {
  const ep = id ? findEp(id) : null;
  epCtx = { id, payment, selected: new Set(ep ? ep.symptom_ids : []) };
  $("#epTitle").textContent = ep ? "아픔 기록 수정" : "새로 아프기 시작";
  $("#epSub").hidden = !payment;
  $("#epSub").textContent = payment ? `${payment.merchant} ${won(payment.amount)} (${md(payment.paid_on)}) 결제를 첫 방문으로 등록해요. 증상을 고르세요.` : "";
  $("#epDates").hidden = !!payment;
  $("#epStart").value = ep ? ep.started_on : todayStr();
  $("#epEnd").value = ep && ep.recovered_on ? ep.recovered_on : "";
  $("#epNote").value = ep ? ep.note : "";
  $("#epErr").textContent = "";
  $("#newSym").value = "";
  drawChips();
  if ($("#dlgDetail").open) $("#dlgDetail").close();
  $("#dlgEpisode").showModal();
}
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
  if (!epCtx.selected.size) { err.textContent = "증상을 하나 이상 고르세요"; return; }
  const ids = [...epCtx.selected];
  try {
    if (epCtx.payment) {
      await api("POST", `/api/payments/${epCtx.payment.id}/link`, { new_episode_symptom_ids: ids });
      toast("새 아픔과 첫 방문으로 등록했어요");
    } else {
      const start = $("#epStart").value, end = $("#epEnd").value;
      if (!start) { err.textContent = "첫 증상 날짜를 입력하세요"; return; }
      if (end && end < start) { err.textContent = "회복일이 첫 증상 날짜보다 빨라요"; return; }
      const body = { started_on: start, recovered_on: end || null, note: $("#epNote").value, symptom_ids: ids };
      if (epCtx.id) await api("PATCH", `/api/episodes/${epCtx.id}`, body);
      else await api("POST", "/api/episodes", body);
      toast(epCtx.id ? "수정했어요" : "기록을 시작했어요. 병원에 가면 '병원 다녀왔어요'를 누르세요");
    }
    $("#dlgEpisode").close();
    await reload();
  } catch (e) { err.textContent = e.message; }
});
for (const id of ["#epStart", "#epEnd", "#epNote"]) $(id).addEventListener("input", () => { $("#epErr").textContent = ""; });

/* 병원 방문 */
let visitCtx = { id: null };
function openVisit(episodeId, visit = null) {
  visitCtx = { id: visit ? visit.id : null };
  $("#vTitle").textContent = visit ? "방문 기록 수정" : "병원 다녀왔어요";
  const sel = $("#vEpisode");
  const live = S.episodes.filter((e) => !e.recovered_on), rest = S.episodes.filter((e) => e.recovered_on).slice(0, 15);
  sel.replaceChildren(...[...live, ...rest].map((e) => el("option", { value: e.id,
    text: `${epLabel(e)} · ${md(e.started_on)}~${e.recovered_on ? md(e.recovered_on) : "진행 중"}` })));
  if (episodeId) sel.value = String(episodeId);
  $("#vDate").value = visit ? visit.visited_on : todayStr();
  $("#vHospital").value = visit ? visit.hospital : (S.hospitals[0] || "");
  $("#hospitalList").replaceChildren(...S.hospitals.map((h) => el("option", { value: h })));
  for (const r of document.querySelectorAll("#vKind input")) r.checked = r.value === (visit ? visit.kind : "외래");
  $("#vDiag").value = visit ? visit.diagnosis : "";
  $("#vCost").value = visit && visit.cost !== null ? String(visit.cost) : "";
  $("#vNote").value = visit ? visit.note : "";
  $("#vMore").open = !!(visit && (visit.cost !== null || visit.note));
  $("#vErr").textContent = "";
  if ($("#dlgDetail").open) $("#dlgDetail").close();
  if (!S.episodes.length) { toast("먼저 '새로 아프기 시작'으로 아픔을 기록하세요", true); return; }
  $("#dlgVisit").showModal();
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
  };
  if (!body.episode_id) { err.textContent = "어떤 아픔인지 고르세요"; return; }
  if (!body.visited_on) { err.textContent = "날짜를 입력하세요"; return; }
  if (!body.hospital) { err.textContent = "병원 이름을 입력하세요"; return; }
  const ep = findEp(body.episode_id);
  if (ep && body.visited_on < ep.started_on) { err.textContent = `첫 증상 날짜(${md(ep.started_on)})보다 빠른 날짜예요`; return; }
  try {
    if (visitCtx.id) { await api("PATCH", `/api/visits/${visitCtx.id}`, body); toast("수정했어요"); }
    else {
      const r = await api("POST", "/api/visits", body);
      toast(`저장했어요 · 이번 아픔으로 병원 ${r.episode_visit_count}회째`);
    }
    $("#dlgVisit").close();
    await reload();
  } catch (e) { err.textContent = e.message; }
});
for (const id of ["#vDate", "#vHospital", "#vCost"]) $(id).addEventListener("input", () => { $("#vErr").textContent = ""; });

/* 다 나았어요 */
let recoverId = null;
function openRecover(id) {
  const ep = findEp(id);
  recoverId = id;
  $("#rSub").textContent = `${epLabel(ep)} · ${md(ep.started_on)}부터 · 병원 ${ep.visits.length}회`;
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
  try {
    await api("PATCH", `/api/episodes/${recoverId}`, { recovered_on: d });
    $("#dlgRecover").close();
    toast(`다행이에요. ${dayDiff(ep.started_on, d) + 1}일 동안 병원 ${ep.visits.length}회`);
    await reload();
  } catch (e) { $("#rErr").textContent = e.message; }
});
$("#rDate").addEventListener("input", () => { $("#rErr").textContent = ""; });

/* 상세 */
let detailId = null;
function openDetail(id) {
  const ep = findEp(id);
  if (!ep) return;
  detailId = id;
  const info = epInfo(ep);
  $("#dTitle").textContent = epLabel(ep);
  const cost = ep.visits.reduce((s, v) => s + (v.cost || 0), 0);
  const firstGap = ep.visits.length ? dayDiff(ep.started_on, ep.visits[0].visited_on) : null;
  $("#dSub").textContent =
    `${md(ep.started_on)} ~ ${ep.recovered_on ? md(ep.recovered_on) : "진행 중"} · ${info.days}일 · 병원 ${ep.visits.length}회` +
    (firstGap !== null ? ` · 증상 후 ${firstGap}일 만에 첫 방문` : "") + (cost ? ` · ${won(cost)}` : "") +
    (ep.note ? `\n메모: ${ep.note}` : "");
  $("#dSub").style.whiteSpace = "pre-line";
  const box = $("#dVisits");
  box.replaceChildren(...(ep.visits.length ? ep.visits.map((v, i) => {
    const gap = i ? dayDiff(ep.visits[i - 1].visited_on, v.visited_on) : null;
    return el("div", { class: "v-item" },
      el("div", { class: "when", text: md(v.visited_on) }),
      el("div", { class: "what" },
        `${v.hospital}${v.kind !== "외래" ? ` (${v.kind})` : ""}`,
        el("small", { text: [v.diagnosis, v.cost !== null ? won(v.cost) : "",
          `증상 ${dayDiff(ep.started_on, v.visited_on) + 1}일째${gap !== null ? ` · 이전 방문 +${gap}일` : ""}`, v.note]
          .filter(Boolean).join(" · ") })),
      el("div", { class: "ops" },
        el("button", { class: "ghost small", type: "button", text: "수정", onclick: () => openVisit(ep.id, v) }),
        el("button", { class: "ghost small", type: "button", text: "삭제", onclick: async () => {
          if (!confirm(`${md(v.visited_on)} ${v.hospital} 방문 기록을 지울까요?`)) return;
          try { await api("DELETE", `/api/visits/${v.id}`); toast("지웠어요"); await reload(); openDetail(ep.id); }
          catch (e) { toast(e.message, true); }
        }})));
  }) : [el("div", { class: "empty", text: "아직 병원 방문 기록이 없어요" })]));
  $("#dRecover").hidden = !info.ongoing;
  if (!$("#dlgDetail").open) $("#dlgDetail").showModal();
}
$("#dAddVisit").addEventListener("click", () => openVisit(detailId));
$("#dRecover").addEventListener("click", () => openRecover(detailId));
$("#dEdit").addEventListener("click", () => openEpisode(detailId));
$("#dDelete").addEventListener("click", async () => {
  const ep = findEp(detailId);
  if (!confirm(`'${epLabel(ep)}' 기록과 병원 방문 ${ep.visits.length}건을 모두 지울까요? 되돌릴 수 없어요.`)) return;
  try { await api("DELETE", `/api/episodes/${detailId}`); $("#dlgDetail").close(); toast("지웠어요"); await reload(); }
  catch (e) { toast(e.message, true); }
});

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
      }}),
      el("button", { class: "ghost small", type: "button", text: s.active ? "숨기기" : "다시 보이기", onclick: async () => {
        try { await api("PATCH", `/api/symptoms/${s.id}`, { active: !s.active }); await reload(); drawSymList(); }
        catch (e) { $("#symErr").textContent = e.message; }
      }})))));
}
$("#btnSymptoms").addEventListener("click", () => { $("#symErr").textContent = ""; drawSymList(); $("#dlgSymptoms").showModal(); });
$("#symAdd").addEventListener("click", async () => { if (await addSymptom("#symNew", "#symErr")) drawSymList(); });
$("#symNew").addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); $("#symAdd").click(); } });
$("#symNew").addEventListener("input", () => { $("#symErr").textContent = ""; });

/* main */
$("#btnNewEpisode").addEventListener("click", () => openEpisode());
$("#period").addEventListener("change", () => { renderStats(); renderTimeline(); });
document.addEventListener("visibilitychange", () => { if (!document.hidden) reload().catch(() => {}); });
reload().catch((e) => toast(e.message, true));
