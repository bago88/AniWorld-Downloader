/* Recommendations: AniWorld anime that are not in the library yet.
 *
 * The server finds and ranks them in the background; this page shows the
 * result, follows a running scan and queues one series per click.
 */

(function () {
  const list = document.getElementById("recList");
  const statusBox = document.getElementById("recStatus");
  const tasteBox = document.getElementById("recTaste");
  const dismissedBox = document.getElementById("recDismissed");
  const scanBtn = document.getElementById("recScan");

  const POLL_MS = 3000;
  const RELOAD_MS = 15000;

  let pollTimer = null;
  let lastReload = 0;

  function message(text) {
    return `<div class="empty-state">${esc(text)}</div>`;
  }

  function detailsLink(url) {
    return `${window.HOME_URL}?series=${encodeURIComponent(url)}`;
  }

  function timeAgo(seconds) {
    const minutes = Math.max(0, Math.round((Date.now() / 1000 - seconds) / 60));
    if (minutes < 60) return t("missing.minutes_ago", "{m} min ago", { m: minutes });
    return t("missing.hours_ago", "{h} h ago", { h: Math.round(minutes / 60) });
  }

  /* ===== Rendering ===== */
  function languageOptions(entry) {
    return entry.languages
      .map(
        (label) =>
          `<option value="${esc(label)}"${label === entry.language ? " selected" : ""}>${esc(label)}</option>`
      )
      .join("");
  }

  function facts(entry) {
    const parts = [];
    if (entry.year) parts.push(entry.year);
    if (entry.rating) parts.push(entry.rating);
    if (entry.seasons > 1) parts.push(t("rec.seasons", "{n} seasons", { n: entry.seasons }));
    parts.push(t("rec.episodes_out", "{n} episodes out", { n: entry.released }));
    return parts.map(esc).join(" · ");
  }

  function why(entry) {
    if (!entry.why.genres.length) return "";
    let text = entry.why.genres.join(", ");
    if (entry.why.like.length) {
      text += " · " + t("rec.like", "like {titles}", { titles: entry.why.like.join(", ") });
    }
    return `<div class="rec-why">${esc(text)}</div>`;
  }

  function renderCard(entry) {
    const queued = entry.queued
      ? `<span class="status-pill status-queued">${esc(t("missing.queued", "In queue"))}</span>`
      : "";
    return `
      <article class="rec-card" data-url="${esc(entry.series_url)}">
        <a class="rec-poster" href="${esc(detailsLink(entry.series_url))}">
          <img src="${esc(entry.poster || "")}" alt="" loading="lazy" />
        </a>
        <div class="rec-body">
          <div class="rec-head">
            <div class="rec-title" title="${esc(entry.title)}">${esc(entry.title)}</div>
            <div class="rec-score" title="${esc(t("rec.score_hint", "How well it matches your library"))}">${entry.score}%</div>
          </div>
          <div class="library-sub">${facts(entry)} ${queued}</div>
          <div class="rec-genres">${entry.genres.map((genre) => `<span class="rec-genre">${esc(genre)}</span>`).join("")}</div>
          ${why(entry)}
          <p class="rec-desc">${esc(entry.description || "")}</p>
          <div class="missing-actions">
            ${entry.languages.length ? `<select data-language>${languageOptions(entry)}</select>` : ""}
            <button class="btn btn-primary" data-action="queue"${entry.language && !entry.queued ? "" : " disabled"}>
              ${esc(t("rec.queue", "Download"))}</button>
            <a class="btn btn-ghost" href="${esc(detailsLink(entry.series_url))}">${esc(t("missing.details", "Details"))}</a>
            <button class="btn btn-ghost" data-action="dismiss">${esc(t("rec.dismiss", "Not interested"))}</button>
          </div>
        </div>
      </article>`;
  }

  function renderSection(key, title, entries) {
    if (!entries.length) return "";
    return `
      <section class="missing-section" data-section="${key}">
        <h2 class="missing-section-title">${esc(title)} <span class="missing-section-count">${entries.length}</span></h2>
        <div class="rec-grid">${entries.map(renderCard).join("")}</div>
      </section>`;
  }

  function renderTaste(taste) {
    tasteBox.innerHTML = taste.length
      ? `<span class="hint">${esc(t("rec.your_genres", "Your genres:"))}</span> ` +
        taste.map((item) => `<span class="rec-genre">${esc(item.genre)} ${item.share}%</span>`).join("")
      : "";
  }

  function renderDismissed(rows) {
    dismissedBox.hidden = !rows.length;
    dismissedBox.querySelector("[data-count]").textContent = rows.length;
    dismissedBox.querySelector("[data-rows]").innerHTML = rows
      .map(
        (row) => `
        <div class="exclude-result">
          <span class="exclude-result-title">${esc(row.title || row.series_url)}</span>
          <button class="btn btn-ghost" data-undismiss="${esc(row.series_url)}">
            ${esc(t("missing.unignore", "Show again"))}</button>
        </div>`
      )
      .join("");
  }

  const PHASES = {
    library: () => t("rec.phase_library", "Reading your library"),
    catalogue: () => t("rec.phase_catalogue", "Reading AniWorld's lists"),
    candidates: () => t("rec.phase_candidates", "Reading series pages")
  };

  function renderStatus(scan, counts) {
    const parts = [];
    if (scan.running) {
      const phase = PHASES[scan.phase] ? PHASES[scan.phase]() : "";
      const progress = scan.total ? ` ${scan.done} / ${scan.total}` : "";
      parts.push(phase + progress + (scan.current ? ` · ${scan.current}` : ""));
    } else if (scan.finished_at) {
      parts.push(t("rec.scanned", "Last looked {ago}", { ago: timeAgo(scan.finished_at) }));
    }
    if (counts) {
      parts.push(t("rec.library_count", "{library_read} of {library} library anime read", counts));
      if (counts.unchecked) parts.push(t("missing.unchecked", "{unchecked} not checked yet", counts));
    }
    const percent = scan.total ? Math.round((scan.done / scan.total) * 100) : 0;
    statusBox.innerHTML =
      `<div class="hint">${esc(parts.join(" · "))}</div>` +
      (scan.running
        ? `<div class="progress-track"><div class="progress-fill" style="width:${percent}%"></div></div>`
        : "");
    scanBtn.disabled = scan.running;
  }

  function render(data) {
    renderStatus(data.scan, data.counts);
    renderTaste(data.taste || []);
    const html =
      renderSection("new", t("rec.section_new", "New"), data.new) +
      renderSection("for_you", t("rec.section_for_you", "For you"), data.for_you);
    list.innerHTML =
      html ||
      message(
        data.scan.running
          ? t("rec.waiting", "Nothing found so far, still looking.")
          : t("rec.none", "No recommendations right now.")
      );
    renderDismissed(data.dismissed || []);
  }

  /* ===== Loading and the running scan ===== */
  async function load() {
    lastReload = Date.now();
    try {
      const data = await apiFetch("/api/recommendations");
      render(data);
      return data.scan;
    } catch (error) {
      list.innerHTML = message(error.message);
      return null;
    }
  }

  function follow(scan) {
    clearTimeout(pollTimer);
    if (!scan || !scan.running) return;
    pollTimer = setTimeout(poll, POLL_MS);
  }

  async function poll() {
    let scan;
    try {
      scan = await apiFetch("/api/recommendations/status");
    } catch (error) {
      pollTimer = setTimeout(poll, POLL_MS);
      return;
    }
    if (!scan.running || Date.now() - lastReload >= RELOAD_MS) {
      follow(await load());
    } else {
      renderStatus(scan, null);
      follow(scan);
    }
  }

  async function scan(force) {
    try {
      const status = await apiSend("/api/recommendations/scan", "POST", { force });
      renderStatus(status, null);
      follow(status);
    } catch (error) {
      showToast(error.message);
    }
  }

  /* ===== Actions ===== */
  async function queueSeries(card, button) {
    const select = card.querySelector("[data-language]");
    button.disabled = true;
    button.textContent = t("rec.queueing", "Adding...");
    try {
      const result = await apiSend("/api/recommendations/queue", "POST", {
        url: card.dataset.url,
        language: select ? select.value : ""
      });
      showToast(t("missing.queued_toast", "{n} episodes added to the queue", { n: result.episodes }));
      if (window.refreshQueue) window.refreshQueue();
      follow(await load());
    } catch (error) {
      showToast(error.message);
      button.disabled = false;
      button.textContent = t("rec.queue", "Download");
    }
  }

  async function dismiss(card) {
    try {
      await apiSend("/api/recommendations/dismiss", "POST", { url: card.dataset.url });
      follow(await load());
    } catch (error) {
      showToast(error.message);
    }
  }

  list.addEventListener("click", (event) => {
    const card = event.target.closest(".rec-card");
    const action = event.target.closest("[data-action]");
    if (!card || !action) return;
    if (action.dataset.action === "queue") queueSeries(card, action);
    else if (action.dataset.action === "dismiss") dismiss(card);
  });

  dismissedBox.addEventListener("click", async (event) => {
    const button = event.target.closest("[data-undismiss]");
    if (!button) return;
    try {
      await apiSend("/api/recommendations/dismiss", "DELETE", { url: button.dataset.undismiss });
      follow(await load());
    } catch (error) {
      showToast(error.message);
    }
  });

  scanBtn.addEventListener("click", () => scan(true));

  list.innerHTML = message(t("common.loading", "Loading..."));
  load().then(() => scan(false));
})();
