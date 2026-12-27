/* Missing episodes: library series with released episodes that are not on disk.
 *
 * The server checks the series in the background and keeps the results; this
 * page shows them, follows a running scan and queues one series per click.
 */

(function () {
  const list = document.getElementById("missingList");
  const statusBox = document.getElementById("missingStatus");
  const unlinkedBox = document.getElementById("missingUnlinked");
  const ignoredBox = document.getElementById("missingIgnored");
  const scanAllBtn = document.getElementById("missingScanAll");
  const tabs = pageTabs(document.getElementById("missingTabs"), "missing");

  const POLL_MS = 3000;
  const RELOAD_MS = 10000;

  let series = [];
  let unlinked = [];
  let elsewhere = [];
  let pollTimer = null;
  let lastReload = 0;
  let lastDone = -1;
  let lastData = null;

  function message(text) {
    return `<div class="empty-state">${esc(text)}</div>`;
  }

  function seasonName(season) {
    return season.are_movies
      ? t("library.movies", "Movies")
      : `${t("index.season", "Season")} ${season.number}`;
  }

  function detailsLink(url) {
    return `${window.HOME_URL}?series=${encodeURIComponent(url)}`;
  }

  // "Naruto (2002-2007) [imdbid-tt0409591]" -> "Naruto"
  function searchTerm(folder) {
    return folder.replace(/\s*[([].*$/, "").trim() || folder;
  }

  function timeAgo(seconds) {
    const minutes = Math.max(0, Math.round((Date.now() / 1000 - seconds) / 60));
    if (minutes < 60) return t("missing.minutes_ago", "{m} min ago", { m: minutes });
    return t("missing.hours_ago", "{h} h ago", { h: Math.round(minutes / 60) });
  }

  /* ===== Rendering ===== */
  function offered(entry) {
    return Object.keys(entry.languages).filter((label) => entry.languages[label] > 0);
  }

  // Series with nothing out in an allowed language stay hidden; failed checks always show
  function visible(entry) {
    return Boolean(entry.error) || allowedLanguages(offered(entry)).length > 0;
  }

  function languageOptions(entry, chosen) {
    return allowedLanguages(offered(entry))
      .map(
        (label) =>
          `<option value="${esc(label)}"${label === chosen ? " selected" : ""}>` +
          `${esc(label)} (${entry.languages[label]})</option>`
      )
      .join("");
  }

  function renderSeasons(entry) {
    return entry.seasons
      .map(
        (season) => `
        <span class="missing-season">
          ${esc(seasonName(season))}: ${season.missing}
          <button class="link-btn" data-ignore="${season.number}"
            title="${esc(t("missing.ignore_hint", "Hide this season from the list"))}">
            ${esc(t("missing.ignore", "ignore"))}</button>
        </span>`
      )
      .join("");
  }

  function renderError(entry) {
    return `
      <div class="library-node missing-series" data-key="${esc(entry.key)}">
        <div class="missing-head">
          <div>
            <div class="library-name">${esc(entry.folder)}</div>
            <div class="library-sub">${esc(entry.location)} · ${esc(entry.error)}</div>
          </div>
          <div class="missing-actions">
            <button class="btn btn-ghost" data-action="rescan">${esc(t("missing.check", "Check again"))}</button>
            <button class="btn btn-ghost" data-action="relink">${esc(t("missing.relink", "Change link"))}</button>
          </div>
        </div>
      </div>`;
  }

  function renderSeries(entry) {
    if (entry.error) return renderError(entry);
    const chosen = pickLanguage(offered(entry), entry.language);
    const available = entry.languages[chosen] || 0;
    const queued = entry.queued
      ? `<span class="status-pill status-queued">${esc(t("missing.queued", "In queue"))}</span>`
      : "";
    return `
      <div class="library-node missing-series" data-key="${esc(entry.key)}">
        <div class="missing-head">
          <div>
            <div class="library-name">${esc(entry.title || entry.folder)}</div>
            <div class="library-sub">${esc(entry.location)} / ${esc(entry.folder)} ·
              ${esc(t("missing.checked", "checked {ago}", { ago: timeAgo(entry.checked_at) }))}</div>
          </div>
          <div class="missing-count">${esc(t("missing.count", "{n} missing", { n: entry.missing }))} ${queued}</div>
        </div>
        <div class="missing-seasons">${renderSeasons(entry)}</div>
        <div class="missing-actions">
          <select data-language>${languageOptions(entry, chosen)}</select>
          <button class="btn btn-primary" data-action="queue"${available ? "" : " disabled"}>
            ${esc(t("missing.queue", "Download missing"))}</button>
          <a class="btn btn-ghost" href="${esc(detailsLink(entry.series_url))}">${esc(t("missing.details", "Details"))}</a>
          <button class="btn btn-ghost" data-action="rescan">${esc(t("missing.check", "Check again"))}</button>
          <button class="btn btn-ghost" data-action="relink">${esc(t("missing.relink", "Change link"))}</button>
        </div>
      </div>`;
  }

  function renderUnlinked() {
    unlinkedBox.hidden = !unlinked.length;
    unlinkedBox.querySelector("[data-count]").textContent = unlinked.length;
    unlinkedBox.querySelector("[data-rows]").innerHTML = unlinked
      .map(
        (entry) => `
        <div class="missing-link-row" data-key="${esc(entry.key)}" data-folder="${esc(entry.folder)}">
          <div class="library-name">${esc(entry.folder)}</div>
          <div class="library-sub">${esc(entry.location)}</div>
          <div class="inline-form">
            <input type="text" data-url placeholder="https://aniworld.to/anime/stream/..." />
            <button class="btn btn-primary" data-action="link">${esc(t("common.save", "Save"))}</button>
            <button class="btn btn-ghost" data-action="search" data-site="aniworld">AniWorld</button>
            <button class="btn btn-ghost" data-action="search" data-site="sto">S.to</button>
          </div>
          <div class="exclude-results" data-results></div>
        </div>`
      )
      .join("");
  }

  function renderIgnored(ignored) {
    ignoredBox.hidden = !ignored.length;
    ignoredBox.querySelector("[data-count]").textContent = ignored.length;
    ignoredBox.querySelector("[data-rows]").innerHTML = ignored
      .map(
        (row) => `
        <div class="exclude-result">
          <span class="exclude-result-title">${esc(row.folder)} · ${esc(seasonName({ number: row.season }))}
            ${row.reason ? `· ${esc(row.reason)}` : ""}</span>
          <button class="btn btn-ghost" data-unignore="${row.season}" data-folder="${esc(row.folder)}">
            ${esc(t("missing.unignore", "Show again"))}</button>
        </div>`
      )
      .join("");
  }

  function renderStatus(scan, counts) {
    const parts = [];
    if (scan.running) {
      const current = scan.current ? ` · ${scan.current}` : "";
      parts.push(
        t("missing.scanning", "Checking {done} of {total}", { done: scan.done, total: scan.total }) + current
      );
    } else if (scan.finished_at) {
      parts.push(t("missing.scanned", "Last check {ago}", { ago: timeAgo(scan.finished_at) }));
    }
    if (counts) {
      parts.push(
        t("missing.linked", "{linked} of {folders} folders linked to a series", counts)
      );
      if (counts.unchecked) {
        parts.push(t("missing.unchecked", "{unchecked} not checked yet", counts));
      }
    }
    const percent = scan.total ? Math.round((scan.done / scan.total) * 100) : 0;
    statusBox.innerHTML =
      `<div class="hint">${esc(parts.join(" · "))}</div>` +
      (scan.running
        ? `<div class="progress-track"><div class="progress-fill" style="width:${percent}%"></div></div>`
        : "");
    scanAllBtn.disabled = scan.running;
    document.getElementById("missingScanDue").disabled = scan.running;
  }

  const SECTIONS = [
    { key: "anime", title: () => t("missing.section_anime", "Anime"), test: (url) => url.includes("aniworld.to") },
    { key: "series", title: () => t("missing.section_series", "TV series"), test: () => true }
  ];

  function sectionOf(entry) {
    const url = entry.series_url || "";
    return SECTIONS.find((section) => section.test(url)).key;
  }

  function renderSections() {
    return SECTIONS.map((section) => {
      const all = series.filter((entry) => sectionOf(entry) === section.key);
      const shown = all.filter(visible);
      const hidden = all.length - shown.length;
      const hiddenNote = hidden
        ? `<p class="hint">${esc(t("missing.hidden_language", "{n} series only out in other languages are hidden.", { n: hidden }))}</p>`
        : "";
      return `
        <section class="missing-section" data-section="${section.key}" data-count="${shown.length}">
          <h2 class="missing-section-title">${esc(section.title())} <span class="missing-section-count">${shown.length}</span></h2>
          ${shown.length ? shown.map(renderSeries).join("") : message(t("missing.none", "No series is missing an episode."))}
          ${hiddenNote}
        </section>`;
    }).join("");
  }

  // Opens the site's search page in a new tab; loading is done by hand there
  function animeLoadsSearch(title) {
    return `https://www.anime-loads.org/search?q=${encodeURIComponent(title)}`;
  }

  function renderElsewhereRow(row) {
    const others = row.other_languages.length
      ? ` · ${t("missing.elsewhere_only", "on the sites only in {langs}", { langs: row.other_languages.join(", ") })}`
      : "";
    const open = row.series_url
      ? `<a class="btn btn-ghost" href="${esc(detailsLink(row.series_url))}">${esc(t("missing.details", "Details"))}</a>`
      : "";
    return `
      <div class="library-node missing-series">
        <div class="missing-head">
          <div>
            <div class="library-name">${esc(row.title)}</div>
            <div class="library-sub">${esc(row.location)} / ${esc(row.folder)}${esc(others)}</div>
          </div>
          <div class="missing-count">${esc(t("missing.elsewhere_counts", "{missing} missing: {on_disk} of {aired} on disk", row))}</div>
        </div>
        <div class="missing-actions">
          <a class="btn btn-primary" href="${esc(animeLoadsSearch(row.title))}" target="_blank" rel="noopener noreferrer">${esc(t("missing.elsewhere_search", "Search anime-loads"))}</a>
          ${open}
        </div>
      </div>`;
  }

  function renderElsewhere() {
    if (!elsewhere.length) return "";
    return `
      <section class="missing-section" data-section="elsewhere" data-count="${elsewhere.length}">
        <h2 class="missing-section-title">${esc(t("missing.section_elsewhere", "Only elsewhere"))} <span class="missing-section-count">${elsewhere.length}</span></h2>
        <p class="hint">${esc(t("missing.elsewhere_hint", "Jellyfin knows more episodes from TMDB/TVDB than are on disk, and AniWorld and S.to have none of them in German. Episodes out for less than two weeks are left out."))}</p>
        ${elsewhere.map(renderElsewhereRow).join("")}
      </section>`;
  }

  function render(data) {
    lastData = data;
    series = data.series || [];
    unlinked = data.unlinked || [];
    elsewhere = data.elsewhere || [];
    renderStatus(data.scan, data.counts);
    list.innerHTML = series.length
      ? renderSections() + renderElsewhere()
      : elsewhere.length
        ? renderElsewhere()
        : message(
          data.scan.running
            ? t("missing.waiting", "Nothing found so far, the check is still running.")
            : data.scan.finished_at
              ? t("missing.none", "No series is missing an episode.")
              : t("missing.never", "Not checked yet. Press \"Check now\".")
        );
    tabs.update(list);
    renderUnlinked();
    renderIgnored(data.ignored || []);
  }

  languageSwitch(document.getElementById("missingLanguage"), () => lastData && render(lastData));

  /* ===== Loading and the running scan ===== */
  async function load() {
    lastReload = Date.now();
    try {
      const data = await apiFetch("/api/missing");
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
      scan = await apiFetch("/api/missing/status");
    } catch (error) {
      pollTimer = setTimeout(poll, POLL_MS);
      return;
    }
    const finished = !scan.running;
    const progressed = scan.done !== lastDone && Date.now() - lastReload >= RELOAD_MS;
    lastDone = scan.done;
    if (finished || progressed) {
      follow(await load());
    } else {
      renderStatus(scan, null);
      follow(scan);
    }
  }

  async function scan(body) {
    try {
      const status = await apiSend("/api/missing/scan", "POST", body);
      renderStatus(status, null);
      follow(status);
    } catch (error) {
      showToast(error.message);
    }
  }

  /* ===== Actions ===== */
  async function queueSeries(node, button) {
    const language = node.querySelector("[data-language]").value;
    button.disabled = true;
    try {
      const result = await apiSend("/api/missing/queue", "POST", { key: node.dataset.key, language });
      showToast(t("missing.queued_toast", "{n} episodes added to the queue", { n: result.episodes }));
      if (window.refreshQueue) window.refreshQueue();
      follow(await load());
    } catch (error) {
      showToast(error.message);
      button.disabled = false;
    }
  }

  async function ignoreSeason(node, season) {
    const entry = series.find((item) => item.key === node.dataset.key);
    const reason = window.prompt(t("missing.ignore_reason", "Why? (optional)"), "");
    if (reason === null) return;
    try {
      await apiSend("/api/missing/ignore", "POST", { folder: entry.folder, season, reason });
      follow(await load());
    } catch (error) {
      showToast(error.message);
    }
  }

  function relink(node) {
    const entry = series.find((item) => item.key === node.dataset.key);
    const url = window.prompt(t("missing.relink_prompt", "AniWorld or S.to link of this series"), entry.series_url);
    if (url && url.trim() !== entry.series_url) saveLink(node, url.trim());
  }

  async function saveLink(row, url) {
    try {
      await apiSend("/api/missing/link", "POST", { key: row.dataset.key, url });
      showToast(t("missing.linked_toast", "Linked, the series is being checked"));
      follow(await load());
    } catch (error) {
      showToast(error.message);
    }
  }

  async function searchSite(row, site) {
    const results = row.querySelector("[data-results]");
    results.innerHTML = message(t("index.searching", "Searching..."));
    try {
      const data = await apiSend("/api/search", "POST", {
        keyword: searchTerm(row.dataset.folder),
        site
      });
      const hits = (data.results || []).slice(0, 8);
      results.innerHTML = hits.length
        ? hits
            .map(
              (hit) => `
              <div class="exclude-result">
                <span class="exclude-result-title">${esc(decodeEntities(hit.title))}</span>
                <button class="btn btn-ghost" data-pick="${esc(hit.url)}">${esc(t("missing.pick", "Use"))}</button>
              </div>`
            )
            .join("")
        : message(t("missing.no_results", "Nothing found."));
    } catch (error) {
      results.innerHTML = message(error.message);
    }
  }

  list.addEventListener("click", (event) => {
    const node = event.target.closest(".missing-series");
    if (!node) return;
    const action = event.target.closest("[data-action]");
    const ignore = event.target.closest("[data-ignore]");
    if (ignore) ignoreSeason(node, Number(ignore.dataset.ignore));
    else if (action && action.dataset.action === "queue") queueSeries(node, action);
    else if (action && action.dataset.action === "rescan") scan({ key: node.dataset.key });
    else if (action && action.dataset.action === "relink") relink(node);
  });

  list.addEventListener("change", (event) => {
    const select = event.target.closest("[data-language]");
    if (!select) return;
    const entry = series.find((item) => item.key === select.closest(".missing-series").dataset.key);
    const button = select.closest(".missing-series").querySelector('[data-action="queue"]');
    button.disabled = !(entry && entry.languages[select.value]);
  });

  unlinkedBox.addEventListener("click", (event) => {
    const row = event.target.closest(".missing-link-row");
    if (!row) return;
    const pick = event.target.closest("[data-pick]");
    const action = event.target.closest("[data-action]");
    if (pick) saveLink(row, pick.dataset.pick);
    else if (action && action.dataset.action === "link") {
      saveLink(row, row.querySelector("[data-url]").value.trim());
    } else if (action && action.dataset.action === "search") {
      searchSite(row, action.dataset.site);
    }
  });

  ignoredBox.addEventListener("click", async (event) => {
    const button = event.target.closest("[data-unignore]");
    if (!button) return;
    try {
      await apiSend("/api/missing/ignore", "DELETE", {
        folder: button.dataset.folder,
        season: Number(button.dataset.unignore)
      });
      follow(await load());
    } catch (error) {
      showToast(error.message);
    }
  });

  scanAllBtn.addEventListener("click", () => scan({ all: true }));
  document.getElementById("missingScanDue").addEventListener("click", () => scan({}));

  // Nothing is checked on its own: the page shows the last result and follows
  // a check that is already running
  list.innerHTML = message(t("common.loading", "Loading..."));
  load().then(follow);
})();
