const API = "/api";
const $ = (id) => document.getElementById(id);

const history = []; // весь диалог: [{role: "user" | "assistant", content: "..."}]
let busy = false;
const STATUS = { sent: "Отправил", interview: "Собеседование", offer: "Оффер", rejected: "Отказ" };

// ---------- Ошибки ----------

function showError(text) {
  $("error").textContent = text;
  $("error").classList.remove("hidden");
}
function hideError() { $("error").classList.add("hidden"); }

async function request(method, url, body) {
  const res = await fetch(API + url, {
    method,
    headers: body ? { "Content-Type": "application/json" } : {},
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!res.ok) {
    let detail = await res.text();
    try { detail = JSON.parse(detail).detail ?? detail; } catch {}
    throw new Error(`${method} ${url} → ${res.status}: ${typeof detail === "string" ? detail : JSON.stringify(detail)}`);
  }
  return res.json();
}

// ---------- Вкладки ----------

document.querySelectorAll(".tabs button").forEach((btn) => {
  btn.onclick = () => {
    document.querySelectorAll(".tabs button").forEach((b) => b.classList.toggle("active", b === btn));
    document.querySelectorAll(".tab").forEach((t) => t.classList.add("hidden"));
    $("tab-" + btn.dataset.tab).classList.remove("hidden");
  };
});

// ---------- Вакансии ----------

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

async function loadVacancies() {
  try {
    const list = await request("GET", "/vacancies");
    if (!Array.isArray(list)) throw new Error("GET /vacancies вернул не список");
    $("vacancies").innerHTML = "";
    for (const v of list) {
      const li = document.createElement("li");
      li.innerHTML = `
        <div class="title">#${v.id} ${escapeHtml(v.title)}</div>
        <div class="meta">${escapeHtml(v.company)} · ${escapeHtml(v.salary)} · ${escapeHtml(v.format)} · ${escapeHtml(v.city)}</div>
        <div class="actions hidden">
          <button data-act="analyze">Разобрать и сравнить с резюме</button>
          <button data-act="ask">Обсудить в чате</button>
        </div>
        <div class="analysis hidden"></div>`;
      li.onclick = (e) => {
        if (e.target.dataset.act) return;
        li.querySelector(".actions").classList.toggle("hidden");
      };
      li.querySelector('[data-act="analyze"]').onclick = () => analyze(v.id, li.querySelector(".analysis"));
      li.querySelector('[data-act="ask"]').onclick = async () => {
        const full = await request("GET", `/vacancies/${v.id}`);
        $("input").value = `Сравни эту вакансию с моим резюме, найди в базе похожие и напиши сопроводительное:\n\n${full.text}`;
        $("input").focus();
      };
      $("vacancies").appendChild(li);
    }
  } catch (e) {
    if (!String(e.message).includes("404")) showError(e.message);
  }
}

async function analyze(id, box) {
  box.classList.remove("hidden");
  box.textContent = "Разбираю…";
  try {
    const full = await request("GET", `/vacancies/${id}`);
    const a = await request("POST", "/vacancies/analyze", { text: full.text });
    const cls = a.match.score >= 70 ? "good" : a.match.score >= 40 ? "mid" : "bad";
    const salary = a.salary_from || a.salary_to
      ? `${a.salary_from ?? "?"}–${a.salary_to ?? "?"} ${a.currency ?? ""}` : "не указана";
    box.innerHTML = `
      <div><span class="score ${cls}">${a.match.score}%</span> совпадение с резюме</div>
      <div class="meta">Зарплата: ${escapeHtml(salary)} · Формат: ${escapeHtml(a.format ?? "—")}</div>
      <div class="chips">${a.skills.map((s) => `<span class="chip">${escapeHtml(s)}</span>`).join("")}</div>
      <b>Сильные стороны</b><ul>${a.match.strengths.map((s) => `<li>${escapeHtml(s)}</li>`).join("")}</ul>
      <b>Чего не хватает</b><ul>${a.match.gaps.map((s) => `<li>${escapeHtml(s)}</li>`).join("")}</ul>`;
  } catch (e) {
    box.textContent = "Не получилось разобрать";
    showError(e.message);
  }
}

// ---------- Отклики и резюме ----------

async function loadApplications() {
  try {
    const list = await request("GET", "/applications");
    if (!Array.isArray(list)) throw new Error("GET /applications вернул не список");
    $("apps-count").textContent = list.length ? `(${list.length})` : "";
    $("applications").innerHTML = list.length ? "" : '<li class="meta">Откликов пока нет. Попроси ассистента добавить.</li>';
    for (const a of list) {
      const li = document.createElement("li");
      li.innerHTML = `
        <div class="title">${escapeHtml(a.company)}</div>
        <div class="meta">${escapeHtml(a.position)}${a.vacancy_id ? " · вакансия #" + a.vacancy_id : ""}</div>
        <span class="status">${escapeHtml(STATUS[a.status] ?? a.status)}</span>
        ${a.note ? `<div class="note">${escapeHtml(a.note)}</div>` : ""}`;
      $("applications").appendChild(li);
    }
  } catch (e) {
    // На ранних этапах курса этой ручки ещё нет — молча пропускаем 404.
    if (!String(e.message).includes("404")) showError(e.message);
  }
}

async function loadResume() {
  try {
    const r = await request("GET", "/resume");
    $("resume").textContent = r.text;
  } catch (e) {
    if (!String(e.message).includes("404")) showError(e.message);
  }
}

// ---------- Чат ----------

function addBubble(role, text = "") {
  $("messages").querySelector(".hint")?.remove();
  const div = document.createElement("div");
  div.className = `msg ${role}`;
  div.textContent = text;
  $("messages").appendChild(div);
  scrollDown();
  return div;
}

function addTool(event) {
  const el = document.createElement("details");
  el.className = "tool";
  const args = Object.entries(event.input || {})
    .map(([k, v]) => `${k}: ${String(v).slice(0, 60)}`).join(", ");
  el.innerHTML = `<summary>🔧 ${escapeHtml(event.name)}(${escapeHtml(args)})</summary><pre>…</pre>`;
  $("messages").appendChild(el);
  scrollDown();
  return el;
}

function render(text) {
  // Минимальная разметка: экранируем HTML и делаем **жирный**.
  return escapeHtml(text.trim()).replace(/\*\*(.+?)\*\*/g, "<b>$1</b>");
}

function scrollDown() { $("messages").scrollTop = $("messages").scrollHeight; }

async function send(text) {
  if (busy || !text.trim()) return;
  busy = true;
  $("send").disabled = true;
  hideError();

  history.push({ role: "user", content: text });
  addBubble("user", text);

  let bubble = null;   // текущий пузырь ассистента
  let answer = "";     // весь текст ответа — пойдёт в историю
  let lastTool = null;

  try {
    const res = await fetch(API + "/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ messages: history }),
    });
    if (!res.ok) throw new Error(`POST /chat → ${res.status}: ${await res.text()}`);
    if (!res.body) throw new Error("Сервер не вернул поток");

    // Читаем Server-Sent Events: строки вида "data: {...}", разделённые пустой строкой.
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const parts = buffer.split("\n\n");
      buffer = parts.pop();
      for (const part of parts) {
        if (!part.startsWith("data: ")) continue;
        const event = JSON.parse(part.slice(6));

        if (event.type === "text") {
          if (!bubble) {
            if (!event.text.trim()) continue;
            bubble = addBubble("assistant");
            bubble.classList.add("typing");
            bubble.dataset.raw = "";
          }
          bubble.dataset.raw += event.text;
          answer += event.text;
          bubble.innerHTML = render(bubble.dataset.raw);
          scrollDown();
        } else if (event.type === "tool_call") {
          bubble?.classList.remove("typing");
          bubble = null; // после инструмента ответ продолжится в новом пузыре
          lastTool = addTool(event);
        } else if (event.type === "tool_result") {
          if (lastTool) lastTool.querySelector("pre").textContent = event.output;
          if (event.name === "add_application") loadApplications();
        } else if (event.type === "error") {
          showError(event.message);
        }
      }
    }
  } catch (e) {
    showError(e.message);
  } finally {
    bubble?.classList.remove("typing");
    if (answer.trim()) history.push({ role: "assistant", content: answer.trim() });
    else history.pop(); // ответа не было — убираем вопрос, чтобы история не сломалась
    busy = false;
    $("send").disabled = false;
  }
}

$("chat-form").onsubmit = (e) => {
  e.preventDefault();
  const text = $("input").value;
  $("input").value = "";
  send(text);
};
$("input").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) {
    e.preventDefault();
    $("chat-form").requestSubmit();
  }
});
document.querySelectorAll(".prompt").forEach((b) => (b.onclick = () => send(b.textContent)));

loadVacancies();
loadApplications();
loadResume();
