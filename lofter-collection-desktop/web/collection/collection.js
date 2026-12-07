"use strict";

const el = (id) => document.getElementById(id);
const selection = new Set();
let list = null;
let visible = [];
let busy = false;
let pendingAction = null;
let loginAttempt = 0;

function buttonState() {
  el("load").disabled = busy;
  el("export").disabled = busy || !selection.size;
  el("selected-count").textContent = `已选 ${selection.size} 篇`;
  el("select-visible").disabled = !visible.length;
  el("clear-selection").disabled = !selection.size;
}

function showError(message = "") {
  el("error").textContent = message;
  el("error").hidden = !message;
}

function showProgress(message, current = 0, total = 0) {
  el("progress-panel").hidden = false;
  el("progress-text").textContent = total ? `${message}（${current}/${total} 篇）` : message;
  const bar = el("progress");
  if (total) {
    bar.max = total;
    bar.value = current;
  } else {
    bar.removeAttribute("value");
  }
}

function renderArticles() {
  const query = el("search").value.trim().toLocaleLowerCase();
  const direction = el("order").value === "new" ? -1 : 1;
  visible = list.items.filter((article) => article.title.toLocaleLowerCase().includes(query));
  visible.sort((a, b) => {
    if (a.published_at && b.published_at) {
      return direction * (a.published_at - b.published_at) || a.id - b.id;
    }
    if (a.date !== b.date) return a.date ? -1 : 1;
    return direction === -1 ? a.id - b.id : b.id - a.id;
  });
  const rows = document.createDocumentFragment();
  for (const article of visible) {
    const row = document.createElement("li");
    const label = document.createElement("label");
    label.className = "article-row";
    const check = document.createElement("input");
    check.type = "checkbox";
    check.value = article.id;
    check.checked = selection.has(article.id);
    const title = document.createElement("span");
    title.className = "article-name";
    title.textContent = article.title;
    label.append(check, title);
    if (article.date) {
      const date = document.createElement("time");
      date.dateTime = date.textContent = article.date;
      label.append(date);
    }
    row.append(label);
    rows.append(row);
  }
  el("article-list").replaceChildren(rows);
  el("empty").hidden = visible.length > 0;
  el("empty").textContent = list.items.length ? "没有匹配的文章。" : "没有找到可下载的文章。";
  el("filters").hidden = el("selection-footer").hidden = !list.items.length;
  el("article-count").textContent = `${list.items.length} 篇文章`;
  buttonState();
}

function fetchJson(path, body) {
  const options = body === undefined ? {} : {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body),
  };
  return fetch(path, options);
}

const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function readJson(response) {
  if (!response.headers.get("Content-Type")?.includes("application/json")) {
    throw new Error("服务暂时无法响应，请重试。");
  }
  return response.json();
}

async function run(action) {
  if (busy) return;
  busy = true;
  buttonState();
  showError();
  el("result").hidden = true;
  showProgress(action.kind === "list" ? "正在加载作者文章" : "正在准备合集");

  try {
    const response = await fetchJson(action.path, action.payload);
    const data = await readJson(response);
    if (data.code === "login_required") {
      openLogin(action);
      return;
    }
    if (!response.ok) throw new Error(data.error);
    const jobPath = "/api/jobs/" + encodeURIComponent(data.job_id);
    while (true) {
      await delay(900);
      const poll = await fetchJson(jobPath);
      const job = await readJson(poll);
      if (!poll.ok) throw new Error(job.error);
      if (job.status === "login_required") {
        openLogin(action);
        return;
      }
      if (job.status === "failed") {
        if (job.result.failed?.length) {
          el("result-title").textContent = job.error;
          el("result-text").textContent = `${job.result.failed.length} 篇文章下载失败。`;
          renderFailures(job.result.failed);
          el("download").hidden = true;
          el("result").hidden = false;
          el("result-title").focus();
          return;
        }
        throw new Error(job.error);
      }
      if (job.status === "completed") {
        if (action.kind === "list") {
          list = job.result;
          selection.clear();
          el("search").value = "";
          el("author-name").textContent = list.author;
          el("articles").hidden = false;
          renderArticles();
        } else {
          showDownload(jobPath + "/epub", job.result);
        }
        return;
      }
      showProgress(job.message || "正在处理", job.current, job.total);
    }
  } catch (error) {
    showError(error instanceof TypeError ? "连接中断，请检查网络后重试。" : error.message);
  } finally {
    busy = false;
    buttonState();
    el("progress-panel").hidden = true;
  }
}

function renderFailures(titles) {
  el("failed").open = false;
  el("failed").hidden = !titles.length;
  el("failed-list").replaceChildren(...titles.map((title) => {
    const row = document.createElement("li");
    row.textContent = title;
    return row;
  }));
}

function showDownload(path, result) {
  const messages = [`已收录 ${result.succeeded} 篇文章。点击保存后可在 Windows「下载」文件夹找到 EPUB。`];
  if (result.failed.length) messages.push(`${result.failed.length} 篇未能下载。`);
  if (result.image_failures) messages.push(`有 ${result.image_failures} 处图片未能嵌入。`);
  el("result-title").textContent = "EPUB 已生成";
  el("result-text").textContent = messages.join("");
  renderFailures(result.failed);
  el("download").href = path;
  el("download").hidden = false;
  el("result").hidden = false;
  el("result-title").focus();
}

function openLogin(action) {
  pendingAction = action;
  el("login").showModal();
  startLogin();
}

async function startLogin() {
  const attempt = ++loginAttempt;
  const isActive = () => attempt === loginAttempt && el("login").open;
  const statusText = el("login-status");
  const retry = el("retry-login");
  retry.disabled = true;
  statusText.textContent = "正在打开 LOFTER 登录窗口…";
  try {
    const response = await fetchJson("/api/login", {});
    const result = await readJson(response);
    if (!response.ok) throw new Error(result.error);
    if (!isActive()) return;
    statusText.textContent = "等待登录完成…";
    while (isActive()) {
      await delay(1300);
      if (!isActive()) return;
      const response = await fetchJson("/api/login");
      const result = await readJson(response);
      if (!isActive()) return;
      if (!response.ok) throw new Error(result.error);
      if (result.status === "expired") throw new Error("登录窗口已关闭或超时，请重新打开。");
      if (result.status === "signed_in") {
        const action = pendingAction;
        el("login").close();
        if (action) run(action);
        return;
      }
    }
  } catch (error) {
    if (isActive()) statusText.textContent = error.message || "登录中断，请重试。";
  } finally {
    if (isActive()) retry.disabled = false;
  }
}

el("author-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const authorId = el("author-id").value.trim();
  if (!authorId) {
    showError("请输入 LOFTER 作者 ID。");
    return;
  }
  run({kind: "list", path: "/api/articles", payload: {author_id: authorId}});
});
el("search").addEventListener("input", renderArticles);
el("order").addEventListener("change", renderArticles);
el("article-list").addEventListener("change", (event) => {
  const id = Number(event.target.value);
  if (event.target.checked) selection.add(id);
  else selection.delete(id);
  buttonState();
});
el("select-all").addEventListener("click", () => {
  for (const article of list.items) selection.add(article.id);
  renderArticles();
});
el("select-visible").addEventListener("click", () => {
  for (const article of visible) selection.add(article.id);
  renderArticles();
});
el("clear-selection").addEventListener("click", () => {
  selection.clear();
  renderArticles();
});
el("export").addEventListener("click", () => {
  run({kind: "export", path: "/api/epub",
       payload: {list_id: list.list_id, ids: [...selection]}});
});
el("retry-login").addEventListener("click", startLogin);
el("login").addEventListener("close", () => {
  loginAttempt++;
  pendingAction = null;
});
