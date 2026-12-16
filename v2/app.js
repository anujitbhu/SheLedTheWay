/* The Daily Desk, live. Reads /v2/api/stories; actions post to the same /review and /schedule the board uses.
   The clickable mock-up this replaced is kept in design/. */
(() => {
  const app = document.getElementById("app");
  let data = null;

  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  const day = (d) => new Date(d + "T00:00:00").toLocaleDateString("en-GB", { weekday: "short", day: "numeric", month: "short" });
  const media = (p) => "/media/" + p.split("/").map(encodeURIComponent).join("/");

  // key: [label, stamp colour, needs the owner]
  const STATE = {
    problem: ["Problem", "attention", true],
    video: ["Video to review", "gold", true],
    script: ["Script to review", "gold", true],
    changes: ["Changes requested", "idle", false],
    rendering: ["Waiting for render", "idle", false],
    scheduled: ["Scheduled", "live", false],
    published: ["Published", "done", false],
    planned: ["Not written", "idle", false],
  };
  const stamp = (s) => `<span class="stamp ${STATE[s.state][1]}">${STATE[s.state][0]}</span>`;

  const top = (here) => `<header class="topbar">
    <a class="brand" href="#/"><span class="brand-name">SheLedTheWay<span class="brand-dot">.</span></span><span class="brand-sub">The daily desk</span></a>
    <nav class="nav" aria-label="Primary">
      <a href="#/" ${here === "desk" ? 'aria-current="page"' : ""}>Desk</a>
      <a href="#/calendar" ${here === "cal" ? 'aria-current="page"' : ""}>Calendar</a>
      <a href="/">Old board</a>
    </nav></header>`;

  const row = (s) => `<a class="lrow" href="#/story/${esc(s.date)}">
    <span class="lrow-date">${esc(day(s.date))}</span>
    <span class="lrow-name">${esc(s.woman)}<small>${esc(s.format)} · ${esc(s.pillar)}</small></span>
    <span class="lrow-note">${esc(s.note)}</span>${stamp(s)}</a>`;

  function desk(filter) {
    const counts = {};
    data.stories.forEach((s) => (counts[s.state] = (counts[s.state] || 0) + 1));
    const waiting = data.stories.filter((s) => STATE[s.state][2]);
    const list = filter ? data.stories.filter((s) => s.state === filter) : waiting;
    const chips = [["", "Needs you", waiting.length]].concat(Object.keys(STATE).map((k) => [k, STATE[k][0], counts[k] || 0]))
      .filter(([k, , n]) => !k || n)
      .map(([k, label, n]) => `<a class="btn btn-sm ${(filter || "") === k ? "btn-primary" : "btn-ghost"}" href="#/${k ? "list/" + k : ""}">${label} ${n}</a>`).join("");
    return top("desk") + `<main id="main" class="page"><div class="page-head"><h1>${filter ? STATE[filter][0] : "Needs you"}</h1></div>
      <div class="chips">${chips}</div>
      <div class="llist">${list.map(row).join("") || '<p class="empty">Nothing here.</p>'}</div></main>`;
  }

  function calendar() {
    if (!data.stories.length) return top("cal") + '<main id="main" class="page"><p class="empty">No stories.</p></main>';
    const byDate = Object.fromEntries(data.stories.map((s) => [s.date, s]));
    const dates = Object.keys(byDate).sort();
    const iso = (d) => new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
    const d = new Date(dates[0] + "T00:00:00");
    d.setDate(d.getDate() - ((d.getDay() + 6) % 7));
    let cells = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"].map((x) => `<div class="cdow">${x}</div>`).join("");
    while (iso(d) <= dates[dates.length - 1]) {
      for (let i = 0; i < 7; i++, d.setDate(d.getDate() + 1)) {
        const s = byDate[iso(d)];
        cells += s ? `<a class="ccell" href="#/story/${s.date}"><span>${esc(day(s.date))}</span><b>${esc(s.woman)}</b>${stamp(s)}</a>`
          : `<div class="ccell"><span>${esc(day(iso(d)))}</span></div>`;
      }
    }
    return top("cal") + `<main id="main" class="page"><div class="page-head"><h1>Calendar</h1></div><div class="cgrid">${cells}</div></main>`;
  }

  const form = (action, s, fields, inner) => `<form method="post" action="${action}" class="actform">
    <input type="hidden" name="csrf" value="${esc(data.csrf)}"><input type="hidden" name="back" value="v2">
    <input type="hidden" name="date" value="${esc(s.date)}">${fields}${inner}</form>`;
  const hidden = (k, v) => `<input type="hidden" name="${k}" value="${v}">`;

  const approve = (s, stage, label) => form("/review", s, hidden("stage", stage) + hidden("decision", "Approved"),
    (stage === "video" ? '<label class="confirm"><input type="checkbox" name="confirm" value="1" required> I understand this lets the publisher post it to Instagram.</label>' : "")
    + `<button class="btn btn-primary">${label}</button>`);
  const changes = (s, stage) => `<details><summary>Ask for changes instead</summary>${form("/review", s,
    hidden("stage", stage) + hidden("decision", "Changes requested"),
    '<textarea name="note" rows="3" required placeholder="What should change?"></textarea><button class="btn btn-ghost">Send</button>')}</details>`;

  function action(s) {
    switch (s.state) {
      case "script": return ["Read the script below, then approve it. The video is made after that.", approve(s, "script", "Approve script") + changes(s, "script")];
      case "video": return ["Watch it below, then approve it for publishing.", approve(s, "video", "Approve for publishing") + changes(s, "video")];
      case "problem": return [s.note, s.media.length ? approve(s, "video", "Approve again") : ""];
      case "scheduled": return [s.note, form("/schedule", s, "", `<label class="confirm">Slot (IST)
          <input name="time_ist" value="${esc(s.time)}" required pattern="([0-9]{4}-[0-9]{2}-[0-9]{2} )?[0-2][0-9]:[0-5][0-9]"></label>
          <button class="btn btn-ghost">Change slot</button>`)];
      case "published": return ["Live on Instagram.", s.link ? `<a class="btn btn-primary" href="${esc(s.link)}" target="_blank" rel="noopener">Open the post</a>` : ""];
      case "rendering": return ["Script approved. The video is made on the next pipeline run. Nothing for you to do.", ""];
      case "changes": return ["Your changes are being worked on. Nothing for you to do.", ""];
      default: return ["The script has not been written yet. Nothing for you to do.", ""];
    }
  }

  function story(date) {
    const s = data.stories.find((x) => x.date === date);
    if (!s) return top("desk") + '<main id="main" class="page"><p class="empty">No story on that date.</p></main>';
    const [say, buttons] = action(s);
    const view = !s.media.length ? '<p class="empty">No video or slides yet.</p>'
      : s.kind === "video" ? `<video controls preload="metadata" src="${media(s.media[0])}"></video>`
      : `<div class="slides">${s.media.map((p, i) => `<img loading="lazy" src="${media(p)}" alt="Slide ${i + 1}">`).join("")}</div>`;
    const text = s.sections.map((x) => `<section class="script-block"><div class="script-label">${esc(x.title)}</div><div class="pre">${esc(x.body)}</div></section>`).join("");
    return top("desk") + `<main id="main" class="page"><div class="page-head"><div><h1>${esc(s.woman)}</h1>
        <p class="sub">${esc(day(s.date))} · ${esc(s.format)} · ${esc(s.pillar)}</p></div></div>
      <div class="gate-note">${stamp(s)}<p class="say">${esc(say)}</p>${buttons}</div>
      <div class="sgrid"><div>${view}</div><div>${text}
        ${s.sections.length ? `<a class="btn btn-sm btn-ghost" href="/story/${esc(s.date)}/edit">Edit the text</a>` : ""}</div></div></main>`;
  }

  function route() {
    const [, view, arg] = location.hash.split("/");
    app.innerHTML = view === "story" ? story(arg) : view === "calendar" ? calendar() : desk(view === "list" && STATE[arg] ? arg : "");
    const msg = new URLSearchParams(location.search).get("m");
    if (msg) app.querySelector("main").insertAdjacentHTML("afterbegin", `<p class="flashline" role="status">${esc(msg)}</p>`);
    window.scrollTo(0, 0);
  }

  fetch("/v2/api/stories", { cache: "no-store" })
    .then((r) => { if (!r.ok || r.redirected) throw new Error(); return r.json(); })
    .then((d) => { data = d; route(); window.addEventListener("hashchange", route); })
    .catch(() => { app.innerHTML = '<p style="padding:24px">Could not load. <a href="/login">Sign in</a>, then reload this page.</p>'; });
})();
