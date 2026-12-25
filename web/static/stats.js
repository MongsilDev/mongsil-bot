// Labs 저장소의 src/stats/client.ts를 자바스크립트로 옮긴 사본. 받는 화면과 링크는 Labs의 names.ts에 있어야 기록됨
(function () {
if (location.hostname !== "bot.mongsil.dev") return;

// 화면별 방문과 조작 횟수 집계. 쿠키와 저장소를 쓰지 않아 같은 방문인지는 이 탭의 메모리로만 판단
// 닉네임과 검색어가 나가지 않게 주소는 정해 둔 이름으로 바꾸고, 쿼리는 이름만 보냄
const URL_TO = "https://labs.mongsil.dev/api/stat";
const MISSING = "?";
/** 종일 켜 두는 방송 화면. 몽실봇에는 없음 */
const LIVE = {};
const WAIT = 10_000;
const LIVE_STEP = 5 * 60_000;
/** 서버가 받는 한 기록의 최대 횟수 */
const MAX_COUNT = 50;
const BATCH = 40;
/** 주소를 정해 둔 이름으로 바꿈. 목록에 없으면 ?로 바꾸어 주소를 보내지 않음 */
function pageOf(path, pages) {
  const clean = path.replace(/(.)\/+$/, "$1");
  if (pages.includes(clean) && !clean.includes("*"))
    return clean;
  const s = clean.split("/");
  const hit = pages.find((p) => {
    if (!p.includes("*"))
      return false;
    const m = p.split("/");
    return m.length === s.length && m.every((x, i) => x === "*" || x === s[i]);
  });
  return hit ?? MISSING;
}
/** 두 쿼리에서 값이 달라진 이름 */
function changed(a, b) {
  const x = new URLSearchParams(a);
  const y = new URLSearchParams(b);
  return [...new Set([...x.keys(), ...y.keys()])].filter((k) => x.get(k) !== y.get(k));
}
const QUERY = /(^|\.)(dcinside\.com|naver\.com|fmkorea\.com|ppomppu\.co\.kr|youtube\.com)$/;
const KEYS = ["id", "no", "clubid", "articleid", "blogId", "logNo", "document_srl", "v"];
/** 서버에 보낼 앞 주소. 쿼리는 글 번호가 거기에 있는 사이트에서 게시판 이름과 번호만 남김 */
function trimRef(raw) {
  let u;
  try {
    u = new URL(raw);
  }
  catch {
    return "";
  }
  const q = QUERY.test(u.hostname) ? KEYS.filter((k) => /^[\w-]{1,40}$/.test(u.searchParams.get(k) ?? "")).map((k) => `${k}=${u.searchParams.get(k)}`) : [];
  return (u.hostname + u.pathname).slice(0, 300) + (q.length ? `?${q.join("&")}` : "");
}
const early = [];
let act = null;
/** 이름을 붙인 조작 한 번을 셈. 이름은 Labs의 allow.ts ACTS에 있어야 기록됨 */
function stat(name) {
  if (act)
    act(name);
  else if (typeof window !== "undefined" && early.length < 20)
    early.push(name);
}
function start(pages, outs = []) {
  if (act || navigator.webdriver)
    return;
  const all = [...pages, ...Object.keys(LIVE)];
  const queue = [];
  let armed = false;
  let touched = false;
  let click = null;
  let timer = 0;
  let view;
  const seen = () => document.visibilityState === "visible";
  const now = () => performance.now();
  const kst = () => Math.floor((Date.now() + 9 * 3_600_000) / 86_400_000);
  function begin(entry, ref = "", utm = "") {
    const p = pageOf(location.pathname, all);
    view = { p, live: p in LIVE, path: location.pathname, search: location.search, entry, ref, utm, shown: 0, since: seen() ? now() : 0, sent: null, stay: false };
    touched = false;
    click = null;
  }
  function note() {
    const v = view;
    if (v.since) {
      v.shown += now() - v.since;
      v.since = seen() ? now() : 0;
    }
    if (v.live)
      return;
    // 뒤에서 열린 채 한 번도 보지 않은 탭은 방문이 아님
    if (!v.shown && !v.sent)
      return;
    const t = Math.round(v.shown / 1000);
    const b = v.entry && !v.stay && t < 10 ? 1 : 0;
    if (!v.sent) {
      const r = { p: v.p, n: 1, t, b };
      if (v.entry) {
        r.e = 1;
        if (v.utm)
          r.u = v.utm;
        else if (v.ref)
          r.r = v.ref;
      }
      queue.push(r);
    }
    else if (v.sent.day !== kst()) {
      // 자정을 넘긴 화면은 오늘 합계에 앞서 보낸 값이 없어 고치지 않음
      return;
    }
    else if (v.sent.t !== t || v.sent.b !== b)
      queue.push({ p: v.p, t, b, ot: v.sent.t, ob: v.sent.b });
    else
      return;
    v.sent = { t, b, day: kst() };
  }
  function flush() {
    // 이 사이트의 Referrer-Policy가 same-origin이라 sendBeacon은 Origin이 null로 나가 Labs가 받지 않음
    while (armed && queue.length)
      fetch(URL_TO, { method: "POST", mode: "no-cors", credentials: "include", keepalive: true, referrerPolicy: "origin", body: JSON.stringify(queue.splice(0, BATCH)) }).catch(() => { });
  }
  act = (name) => {
    // 오류 화면은 저절로 나온 것이라 바로 나감 판단에 넣지 않음
    if (name !== "error")
      view.stay = true;
    const same = queue.find((x) => "a" in x && x.p === view.p && x.a === name && x.c < MAX_COUNT);
    if (same)
      same.c++;
    else
      queue.push({ p: view.p, a: name, c: 1 });
  };
  function moved(back) {
    if (location.pathname === view.path) {
      // 화면이 스스로 주소를 고친 것은 조작이 아니므로 손을 댄 뒤의 변화만 셈
      // n과 q는 닉네임과 검색어 칸이라 검색 횟수로만 셈
      if (touched)
        for (const k of changed(view.search, location.search))
          if (k !== "n" && k !== "q")
            act(`?${k}`);
      view.search = location.search;
      return;
    }
    const from = view.p;
    const by = click;
    view.stay = true;
    note();
    begin(false);
    if (from !== view.p && by?.to !== view.p)
      queue.push({ p: from, to: view.p, w: back ? "back" : "go" });
    if (queue.length >= BATCH / 2)
      flush();
  }
  const link = (e) => {
    const a = e.target?.closest?.("a[href]");
    if (!a || !/^https?:$/.test(a.protocol))
      return;
    const w = a.closest("main") ? "body" : a.closest("footer") ? "foot" : "menu";
    if (a.host !== location.host) {
      if (!outs.includes(a.host))
        return;
      view.stay = true;
      queue.push({ p: view.p, to: a.host, w });
      return;
    }
    if (a.pathname === location.pathname || /^\/(auth|api)\//.test(a.pathname))
      return;
    const to = pageOf(a.pathname, all);
    view.stay = true;
    click = { to };
    if (to !== view.p)
      queue.push({ p: view.p, to, w });
  };
  const named = (e) => e.target?.closest?.("[data-stat]")?.getAttribute("data-stat");
  const on = { capture: true, passive: true };
  addEventListener("click", (e) => {
    link(e);
    // 라디오와 선택 칸은 change로 집계하므로 라벨을 누른 click은 제외
    const name = e.target?.closest?.("button:not([aria-haspopup]),a,summary,[role=option]") && named(e);
    if (name)
      act(name);
  }, on);
  addEventListener("auxclick", (e) => e.button === 1 && link(e), on);
  addEventListener("change", (e) => {
    const name = named(e);
    if (name)
      act(name);
  }, on);
  addEventListener("submit", (e) => e.target?.matches?.("form[role=search]") && act("search"), on);
  for (const k of ["pushState", "replaceState"]) {
    const orig = history[k];
    history[k] = function (...a) {
      orig.apply(this, a);
      moved(false);
    };
  }
  addEventListener("popstate", () => moved(true));
  // 페이지만 열고 나가는 봇을 거르려고 손을 대거나 10초 넘게 본 뒤에만 보냄. analytics.js와 같은 기준
  const arm = () => {
    armed = true;
    clearTimeout(timer);
  };
  const wait = () => {
    clearTimeout(timer);
    if (!armed && seen())
      timer = window.setTimeout(arm, WAIT);
  };
  for (const k of ["pointerdown", "keydown", "scroll", "touchstart", "mousemove"])
    addEventListener(k, () => {
      touched = true;
      if (!armed)
        arm();
    }, on);
  const leave = () => {
    note();
    flush();
  };
  document.addEventListener("visibilitychange", () => {
    wait();
    if (seen())
      view.since ||= now();
    else
      leave();
  });
  addEventListener("pagehide", leave);
  addEventListener("pageshow", (e) => e.persisted && begin(false));
  const ref = trimRef(document.referrer);
  const host = ref.split("/")[0];
  const nav = performance.getEntriesByType("navigation")[0];
  const q = new URLSearchParams(location.search);
  const src = q.get("utm_source");
  // 로그인해야 열리는 화면에 디스코드에서 온 것은 로그인에서 돌아온 것이라 새 방문이 아님
  const inside = host === location.hostname || (host === "discord.com" && /^\/(servers|admin)/.test(location.pathname)) || (nav?.type ?? "navigate") !== "navigate";
  begin(!inside, ref, src ? `${src}/${q.get("utm_campaign") ?? ""}`.slice(0, 60) : "");
  if (view.live) {
    let first = true;
    setInterval(() => {
      if (!seen())
        return;
      queue.push(first ? { p: view.p, live: LIVE_STEP / 60_000, n: 1 } : { p: view.p, live: LIVE_STEP / 60_000 });
      first = false;
      flush();
    }, LIVE_STEP);
  }
  early.splice(0).forEach(act);
  wait();
}

start(["/", "/servers", "/servers/*", "/admin", "/privacy", "/terms"], ["labs.mongsil.dev"]);
})();
