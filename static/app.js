// All note text reaches the DOM via textContent, never innerHTML. Pasted notes
// are untrusted input, and this is the sink where that actually matters.

const $ = (id) => document.getElementById(id);
const state = { userId: null, sessionId: null, summarizing: false, lastUsage: null };

async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  if (!res.ok) {
    let detail = `Request failed (${res.status})`;
    try {
      const body = await res.json();
      if (body.detail) detail = body.detail;
    } catch { /* non-JSON error body */ }
    throw new Error(detail);
  }
  return res.status === 204 ? null : res.json();
}

function showError(message) {
  const box = $("error");
  box.textContent = message;
  box.hidden = false;
}
function clearError() { $("error").hidden = true; }

function fmt(ts) {
  if (!ts) return "—";
  return new Date(ts).toLocaleString(undefined, {
    month: "short", day: "numeric", hour: "numeric", minute: "2-digit",
  });
}

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

// --- users -----------------------------------------------------------------

async function loadUsers(selectId) {
  const users = await api("/api/users");
  const select = $("user-select");
  select.replaceChildren();
  if (users.length === 0) {
    select.append(el("option", "", "No users yet"));
    select.disabled = true;
    state.userId = null;
  } else {
    select.disabled = false;
    for (const u of users) {
      const opt = el("option", "", u.name);
      opt.value = u.id;
      select.append(opt);
    }
    state.userId = Number(selectId ?? users[0].id);
    select.value = String(state.userId);
  }
  await loadSessions();
}

// --- sessions --------------------------------------------------------------

async function loadSessions() {
  const list = $("session-list");
  list.replaceChildren();
  if (state.userId === null) return;

  const sessions = await api(`/api/sessions?user_id=${state.userId}`);
  if (sessions.length === 0) {
    list.append(el("li", "empty", "No sessions yet."));
    return;
  }

  for (const s of sessions) {
    const li = el("li");
    if (s.id === state.sessionId) li.classList.add("active");
    li.append(el("div", "title", s.title));

    const meta = el("div", "meta");
    meta.append(document.createTextNode(
      `${s.note_count} note${s.note_count === 1 ? "" : "s"} · ${fmt(s.last_note_at || s.created_at)}`
    ));
    if (s.is_stale) meta.append(el("span", "stale", " · summary stale"));
    li.append(meta);

    if (s.preview) li.append(el("div", "preview", s.preview));
    li.addEventListener("click", () => selectSession(s.id));
    list.append(li);
  }
}

async function selectSession(id) {
  state.sessionId = id;
  clearError();
  await Promise.all([renderDetail(), loadSessions()]);
}

// --- detail ----------------------------------------------------------------

async function renderDetail() {
  const detail = $("detail");
  if (state.sessionId === null) {
    detail.replaceChildren(el("p", "empty", "Pick a session, or create a new one."));
    return;
  }

  const data = await api(`/api/sessions/${state.sessionId}`);
  const { session, notes, summary, max_seq, is_stale } = data;
  detail.replaceChildren();

  detail.append(el("h3", "", session.title));

  // Three distinct timestamps. Showing one unlabelled reads as a bug, so all
  // three are labelled explicitly.
  const stamps = el("div", "timestamps");
  stamps.append(el("span", "", `Started ${fmt(session.created_at)}`));
  stamps.append(el("span", "", `Last note ${fmt(notes.at(-1)?.created_at)}`));
  stamps.append(el("span", "", `Last summarized ${fmt(summary?.created_at)}`));
  detail.append(stamps);

  // compose
  const compose = el("div", "compose");
  const textarea = document.createElement("textarea");
  textarea.placeholder = "Type or paste session notes…";
  compose.append(textarea);

  const row = el("div", "row");
  const addBtn = el("button", "", "Add note");
  const sumBtn = el("button", "secondary", "Summarize");
  const status = el("span", "empty", "");

  // Client-side mirror of the server's no-op guard. The server is the real
  // check; this just stops the button looking like it will do something.
  const upToDate = summary !== null && !is_stale;
  sumBtn.disabled = notes.length === 0 || upToDate || state.summarizing;
  if (upToDate) status.textContent = "Summary is up to date.";

  row.append(addBtn, sumBtn, status);
  compose.append(row);
  detail.append(compose);

  addBtn.addEventListener("click", async () => {
    const text = textarea.value.trim();
    if (!text) return;
    addBtn.disabled = true;
    clearError();
    try {
      await api(`/api/sessions/${state.sessionId}/notes`, {
        method: "POST",
        body: JSON.stringify({ text }),
      });
      textarea.value = "";
      await Promise.all([renderDetail(), loadSessions()]);
    } catch (e) {
      showError(e.message);
      addBtn.disabled = false;
    }
  });

  sumBtn.addEventListener("click", async () => {
    // Client-side guard is UX; the server's in-flight check is the real one.
    if (state.summarizing) return;
    state.summarizing = true;
    sumBtn.disabled = true;
    status.textContent = "Summarizing…";
    clearError();
    try {
      const res = await api(`/api/sessions/${state.sessionId}/summarize`, { method: "POST" });
      if (res.usage) state.lastUsage = res.usage;
      await Promise.all([renderDetail(), loadSessions()]);
    } catch (e) {
      showError(e.message);
      status.textContent = "";
      sumBtn.disabled = false;
    } finally {
      state.summarizing = false;
    }
  });

  // summary
  if (summary) {
    const box = el("div", "summary");
    const banner = el("div", "banner");
    if (is_stale) {
      banner.classList.add("is-stale");
      banner.textContent =
        `Covers ${summary.covers_through_seq} of ${max_seq} notes — ` +
        `${max_seq - summary.covers_through_seq} new since this was written.`;
    } else {
      banner.textContent = `Covers all ${max_seq} notes · ${summary.model}`;
    }
    box.append(banner, el("div", "", summary.body_text));

    // Cache effectiveness, from the last call this page made. If cache_read
    // stays at 0 across repeated summarizes, the prefix is being invalidated.
    const u = state.lastUsage;
    if (u) {
      box.append(el("div", "usage",
        `Last call — in ${u.input_tokens}, out ${u.output_tokens}, ` +
        `cache read ${u.cache_read_input_tokens}, cache write ${u.cache_creation_input_tokens}`));
    }
    detail.append(box);
  }

  // notes
  detail.append(el("h2", "", `Raw notes (${notes.length})`));
  if (notes.length === 0) {
    detail.append(el("p", "empty", "Nothing yet."));
  }
  for (const n of notes) {
    const note = el("div", "note");
    note.append(el("div", "meta", `#${n.seq} · ${fmt(n.created_at)}`));
    note.append(el("div", "", n.text));
    detail.append(note);
  }
}

// --- wiring ----------------------------------------------------------------

$("user-select").addEventListener("change", async (e) => {
  state.userId = Number(e.target.value);
  state.sessionId = null;
  clearError();
  await Promise.all([loadSessions(), renderDetail()]);
});

$("add-user").addEventListener("click", async () => {
  const input = $("new-user");
  const name = input.value.trim();
  if (!name) return;
  clearError();
  try {
    const user = await api("/api/users", {
      method: "POST",
      body: JSON.stringify({ name }),
    });
    input.value = "";
    state.sessionId = null;
    await loadUsers(user.id);
    await renderDetail();
  } catch (e) {
    showError(e.message);
  }
});

$("new-session").addEventListener("click", async () => {
  if (state.userId === null) {
    showError("Add a user first.");
    return;
  }
  const title = prompt("Session title:", "Untitled session");
  if (title === null) return;
  clearError();
  try {
    const s = await api("/api/sessions", {
      method: "POST",
      body: JSON.stringify({ user_id: state.userId, title }),
    });
    await selectSession(s.id);
  } catch (e) {
    showError(e.message);
  }
});

loadUsers().catch((e) => showError(e.message));
