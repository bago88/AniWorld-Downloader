/* Quality: library videos below a resolution, with better copies to fetch.
 *
 * The server reads the height of every file in the background and keeps it;
 * this page shows the low ones, asks the site about an episode on request and
 * queues a better copy that replaces the old file once it is complete.
 */

(function () {
  const list = document.getElementById("qualityList");
  const tabs = pageTabs(document.getElementById("qualityTabs"), "quality");
  const statusBox = document.getElementById("qualityStatus");
  const ignoredBox = document.getElementById("qualityIgnored");
  const scanBtn = document.getElementById("qualityScan");

  const POLL_MS = 3000;
  const RELOAD_MS = 10000;

  let series = [];
  // Folders start folded; the ones opened stay open across reloads
  const openIds = new Set();
  let pollTimer = null;
  let lastReload = 0;

  const SECTIONS = [
    { key: "anime", title: () => t("quality.section_anime", "Anime") },
    { key: "series", title: () => t("quality.section_series", "TV series") },
    { key: "movies", title: () => t("quality.section_movies", "Movies") }
  ];

  function message(text) {
    return `<div class="empty-state">${esc(text)}</div>`;
  }

  // "Naruto (2002-2007) [imdbid-tt0409591]" -> "Naruto"
  function searchTerm(folder) {
    return folder.replace(/\s*[([].*$/, "").trim() || folder;
  }

  function searchLink(folder) {
    const site = window.MOVIE_SEARCH_SITE ? `&site=${encodeURIComponent(window.MOVIE_SEARCH_SITE)}` : "";
    return `${window.HOME_URL}?q=${encodeURIComponent(searchTerm(folder))}${site}`;
  }

  function timeAgo(seconds) {
    const minutes = Math.max(0, Math.round((Date.now() / 1000 - seconds) / 60));
    if (minutes < 60) return t("missing.minutes_ago", "{m} min ago", { m: minutes });
    const hours = Math.round(minutes / 60);
    if (hours < 48) return t("missing.hours_ago", "{h} h ago", { h: hours });
    return t("quality.days_ago", "{d} days ago", { d: Math.round(hours / 24) });
  }

  function findEntry(node) {
    return series.find((entry) => entry.id === node.dataset.id);
  }

  /* ===== Rendering ===== */
  function checkText(file) {
    if (file.queued) return t("quality.queued", "In queue");
    if (file.checking) return t("quality.checking", "Checking...");
    const check = file.check;
    if (!check) return "";
    if (check.error) return check.error;
    return `${check.site}: ${check.height}p · ${timeAgo(check.checked_at)}`;
  }

  function renderFile(entry, file) {
    const episodeActions = entry.section === "movies" || !file.checkable
      ? ""
      : `
        <button class="btn btn-ghost" data-action="check"${file.checking ? " disabled" : ""}>
          ${esc(t("quality.check", "Check"))}</button>
        <button class="btn btn-primary" data-action="upgrade"${file.better && !file.queued ? "" : " disabled"}>
          ${esc(t("quality.upgrade", "Download better"))}</button>`;
    return `
      <div class="quality-file" data-path="${esc(file.path)}">
        <span class="status-pill">${file.height}p</span>
        <span class="quality-file-name">${esc(file.name)}</span>
        <span class="library-sub quality-file-check">${esc(checkText(file))}</span>
        <span class="missing-actions">${episodeActions}</span>
      </div>`;
  }

  function renderSeries(entry) {
    const checkable = entry.files.some((file) => file.checkable);
    const actions = entry.section === "movies"
      ? `<a class="btn btn-ghost" href="${esc(searchLink(entry.folder))}">${esc(t("quality.search", "Search"))}</a>`
      : checkable
        ? `<button class="btn btn-ghost" data-action="check-all">${esc(t("quality.check_all", "Check all"))}</button>`
        : "";
    const unlinked = entry.section !== "movies" && !entry.series_url
      ? ` · ${esc(t("quality.unlinked", "not linked to a series"))}`
      : "";
    const open = openIds.has(entry.id);
    return `
      <div class="library-node missing-series quality-series${open ? " open" : ""}" data-id="${esc(entry.id)}">
        <div class="missing-head quality-head" role="button" tabindex="0" aria-expanded="${open}">
          <div>
            <div class="library-name"><span class="quality-arrow">&#9654;</span> ${esc(entry.folder)}</div>
            <div class="library-sub">${esc(entry.location)}${unlinked}</div>
          </div>
          <div class="missing-count">${esc(t("quality.count", "{n} files", { n: entry.files.length }))}</div>
        </div>
        <div class="quality-files">${entry.files.map((file) => renderFile(entry, file)).join("")}</div>
        <div class="missing-actions">
          ${actions}
          <button class="btn btn-ghost" data-action="ignore">${esc(t("quality.ignore", "Ignore"))}</button>
        </div>
      </div>`;
  }

  function renderSections(minHeight) {
    return SECTIONS.map((section) => {
      const entries = series.filter((entry) => entry.section === section.key);
      const body = entries.length
        ? entries.map(renderSeries).join("")
        : message(t("quality.none", "No video is below {h}p.", { h: minHeight }));
      return `
        <section class="missing-section" data-section="${section.key}" data-count="${entries.length}">
          <h2 class="missing-section-title">${esc(section.title())} <span class="missing-section-count">${entries.length}</span></h2>
          ${body}
        </section>`;
    }).join("");
  }

  function renderIgnored(ignored) {
    ignoredBox.hidden = !ignored.length;
    ignoredBox.querySelector("[data-count]").textContent = ignored.length;
    ignoredBox.querySelector("[data-rows]").innerHTML = ignored
      .map(
        (row) => `
        <div class="exclude-result">
          <span class="exclude-result-title">${esc(row.folder)}</span>
          <button class="btn btn-ghost" data-unignore="${esc(row.folder_key)}">
            ${esc(t("missing.unignore", "Show again"))}</button>
        </div>`
      )
      .join("");
  }

  function renderStatus(status, minHeight) {
    const scan = status.scan;
    const parts = [];
    if (scan.running && scan.phase === "listing") {
      parts.push(t("quality.listing", "Looking for videos") + (scan.current ? ` · ${scan.current}` : ""));
    } else if (scan.running) {
      parts.push(
        t("quality.scanning", "Reading {done} of {total}", { done: scan.done, total: scan.total }) +
          (scan.current ? ` · ${scan.current}` : "")
      );
    } else if (scan.finished_at) {
      parts.push(t("quality.scanned", "Last scan {ago}", { ago: timeAgo(scan.finished_at) }));
    }
    if (minHeight) parts.push(t("quality.threshold", "below {h}p", { h: minHeight }));
    if (status.checks.pending.length) {
      parts.push(t("quality.checks_pending", "{n} checks waiting", { n: status.checks.pending.length }));
    }
    const percent = scan.total ? Math.round((scan.done / scan.total) * 100) : 0;
    statusBox.innerHTML =
      `<div class="hint">${esc(parts.join(" · "))}</div>` +
      (scan.running && scan.phase !== "listing"
        ? `<div class="progress-track"><div class="progress-fill" style="width:${percent}%"></div></div>`
        : "");
    scanBtn.disabled = scan.running;
  }

  function render(data) {
    series = data.series || [];
    renderStatus(data, data.min_height);
    list.innerHTML =
      !data.scan.running && !data.scan.finished_at
        ? message(t("quality.never", "Not scanned yet. Press \"Scan again\"."))
        : series.length || !data.scan.running
          ? renderSections(data.min_height)
          : message(t("quality.waiting", "Nothing found so far, the scan is still running."));
    tabs.update(list);
    renderIgnored(data.ignored || []);
  }

  /* ===== Loading and following the scan and the checks ===== */
  function busy(status) {
    return status && (status.scan.running || status.checks.running);
  }

  async function load() {
    lastReload = Date.now();
    try {
      const data = await apiFetch("/api/quality");
      render(data);
      return data;
    } catch (error) {
      list.innerHTML = message(error.message);
      return null;
    }
  }

  function follow(status) {
    clearTimeout(pollTimer);
    if (busy(status)) pollTimer = setTimeout(poll, POLL_MS);
  }

  async function poll() {
    let status;
    try {
      status = await apiFetch("/api/quality/status");
    } catch (error) {
      pollTimer = setTimeout(poll, POLL_MS);
      return;
    }
    if (!busy(status) || Date.now() - lastReload >= RELOAD_MS) {
      follow(await load());
    } else {
      renderStatus(status, null);
      follow(status);
    }
  }

  async function post(url, body, method = "POST") {
    try {
      const status = await apiSend(url, method, body);
      follow(await load());
      return status;
    } catch (error) {
      showToast(error.message);
      return null;
    }
  }

  /* ===== Actions ===== */
  function check(paths) {
    return post("/api/quality/check", { paths });
  }

  async function upgrade(path, button) {
    button.disabled = true;
    const result = await post("/api/quality/upgrade", { path });
    if (!result) {
      button.disabled = false;
      return;
    }
    showToast(t("quality.queued_toast", "Better copy added to the queue"));
    if (window.refreshQueue) window.refreshQueue();
  }

  function toggle(head) {
    const node = head.closest(".quality-series");
    const open = !node.classList.contains("open");
    node.classList.toggle("open", open);
    head.setAttribute("aria-expanded", String(open));
    if (open) openIds.add(node.dataset.id);
    else openIds.delete(node.dataset.id);
  }

  list.addEventListener("keydown", (event) => {
    const head = event.target.closest(".quality-head");
    if (head && (event.key === "Enter" || event.key === " ")) {
      event.preventDefault();
      toggle(head);
    }
  });

  list.addEventListener("click", (event) => {
    const head = event.target.closest(".quality-head");
    if (head) {
      toggle(head);
      return;
    }
    const node = event.target.closest(".missing-series");
    const action = event.target.closest("[data-action]");
    if (!node || !action) return;
    const entry = findEntry(node);
    const row = event.target.closest(".quality-file");
    if (action.dataset.action === "check") check([row.dataset.path]);
    else if (action.dataset.action === "upgrade") upgrade(row.dataset.path, action);
    else if (action.dataset.action === "check-all") {
      check(entry.files.filter((file) => file.checkable).map((file) => file.path));
    } else if (action.dataset.action === "ignore") post("/api/quality/ignore", { key: entry.key });
  });

  ignoredBox.addEventListener("click", (event) => {
    const button = event.target.closest("[data-unignore]");
    if (button) post("/api/quality/ignore", { key: button.dataset.unignore }, "DELETE");
  });

  scanBtn.addEventListener("click", () => post("/api/quality/scan", { force: true }));

  list.innerHTML = message(t("common.loading", "Loading..."));
  load().then(() => post("/api/quality/scan", {}));
})();
