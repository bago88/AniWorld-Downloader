/* Recommendations: anime, series and movies that are not in the library yet.
 *
 * The server finds and ranks them in the background; this page shows the
 * result per site, follows a running scan, queues one series per click and
 * keeps the watchlist of series that have no episode yet.
 */

(function () {
  const list = document.getElementById("recList");
  const statusBox = document.getElementById("recStatus");
  const watchBox = document.getElementById("recWatchlist");
  const dismissedBox = document.getElementById("recDismissed");
  const scanBtn = document.getElementById("recScan");
  const tabs = pageTabs(document.getElementById("recTabs"), "recommendations");

  const POLL_MS = 3000;
  const RELOAD_MS = 15000;

  let pollTimer = null;
  let lastReload = 0;
  let watchlistOn = false;
  let lastData = null;

  const SITE_TITLES = {
    anime: () => t("missing.section_anime", "Anime"),
    series: () => t("missing.section_series", "TV series"),
    movies: () => t("rec.section_movies", "Movies")
  };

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

  const ALL_LANGUAGES = ["German Dub", "German Sub", "English Dub", "English Sub"];

  /* ===== Rendering ===== */
  // The German-only switch narrows the choice; a watchlist row keeps its own language
  function languageOptions(languages, chosen, keep) {
    const shown = keep ? languages : allowedLanguages(languages);
    return shown
      .filter((label) => !(window.ENGLISH_SUB_DISABLED && label === "English Sub"))
      .map((label) => `<option value="${esc(label)}"${label === chosen ? " selected" : ""}>${esc(label)}</option>`)
      .join("");
  }

  function facts(entry) {
    const parts = [];
    if (entry.year) parts.push(entry.year);
    if (entry.rating) parts.push(entry.rating);
    if (entry.seasons > 1) parts.push(t("rec.seasons", "{n} seasons", { n: entry.seasons }));
    parts.push(
      entry.released
        ? t("rec.episodes_out", "{n} episodes out", { n: entry.released })
        : t("rec.nothing_out", "no episode yet")
    );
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

  function actions(entry, soon) {
    const details = `<a class="btn btn-ghost" href="${esc(detailsLink(entry.series_url))}">${esc(t("missing.details", "Details"))}</a>`;
    const dismiss = `<button class="btn btn-ghost" data-action="dismiss">${esc(t("rec.dismiss", "Not interested"))}</button>`;
    if (soon) {
      const watch = watchlistOn
        ? `<select data-language>${languageOptions(ALL_LANGUAGES, pickLanguage(ALL_LANGUAGES, entry.preferred_language))}</select>
           <button class="btn btn-primary" data-action="watch">${esc(t("rec.watch", "Watch for it"))}</button>`
        : "";
      return watch + details + dismiss;
    }
    return `
      ${entry.languages.length ? `<select data-language>${languageOptions(entry.languages, pickLanguage(entry.languages, entry.language))}</select>` : ""}
      <button class="btn btn-primary" data-action="queue"${pickLanguage(entry.languages, entry.language) && !entry.queued ? "" : " disabled"}>
        ${esc(t("rec.queue", "Download"))}</button>
      ${details}${dismiss}`;
  }

  function renderCard(entry, soon) {
    const queued = entry.queued
      ? `<span class="status-pill status-queued">${esc(t("missing.queued", "In queue"))}</span>`
      : "";
    const score = entry.score
      ? `<div class="rec-score" title="${esc(t("rec.score_hint", "How well it matches your library"))}">${entry.score}%</div>`
      : "";
    return `
      <article class="rec-card" data-url="${esc(entry.series_url)}" data-title="${esc(entry.title)}">
        <a class="rec-poster" href="${esc(detailsLink(entry.series_url))}">
          <img src="${esc(entry.poster || "")}" alt="" loading="lazy" />
        </a>
        <div class="rec-body">
          <div class="rec-head">
            <div class="rec-title" title="${esc(entry.title)}">${esc(entry.title)}</div>
            ${score}
          </div>
          <div class="library-sub">${facts(entry)} ${queued}</div>
          <div class="rec-genres">${entry.genres.map((genre) => `<span class="rec-genre">${esc(genre)}</span>`).join("")}</div>
          ${why(entry)}
          <p class="rec-desc">${esc(entry.description || "")}</p>
          <div class="missing-actions">${actions(entry, soon)}</div>
        </div>
      </article>`;
  }

  const ratingClass = (rating) => (rating >= 7 ? "rec-rating-good" : rating >= 6 ? "" : "rec-rating-weak");

  function renderMovie(movie) {
    const score = movie.score
      ? `<div class="rec-score" title="${esc(t("rec.score_hint", "How well it matches your library"))}">${movie.score}%</div>`
      : "";
    const rating = movie.rating
      ? `<span class="rec-rating ${ratingClass(movie.rating)}" title="${esc(t("rec.rating_hint", "{source} rating", { source: movie.rating_source }))}">★ ${movie.rating.toFixed(1)}</span>`
      : "";
    return `
      <article class="rec-card rec-card-movie" data-url="${esc(movie.url)}">
        <a class="rec-poster" href="${esc(detailsLink(movie.url))}">
          <img src="${esc(movie.poster || "")}" alt="" loading="lazy" />
        </a>
        <div class="rec-body">
          <div class="rec-head">
            <div class="rec-title" title="${esc(movie.title)}">${esc(movie.title)}</div>
            ${score}
          </div>
          <div class="library-sub">${esc(movie.site_label)}${movie.year ? ` · ${movie.year}` : ""} ${rating}</div>
          <div class="rec-genres">${(movie.genres || []).map((genre) => `<span class="rec-genre">${esc(genre)}</span>`).join("")}</div>
          ${movie.why ? why(movie) : ""}
          <div class="missing-actions">
            <a class="btn btn-primary" href="${esc(detailsLink(movie.url))}">${esc(t("rec.open_movie", "Open"))}</a>
            <button class="btn btn-ghost" data-action="dismiss">${esc(t("rec.dismiss", "Not interested"))}</button>
          </div>
        </div>
      </article>`;
  }

  function group(title, entries, render) {
    if (!entries.length) return "";
    return `
      <h3 class="rec-group-title">${esc(title)} <span class="missing-section-count">${entries.length}</span></h3>
      <div class="rec-grid">${entries.map(render).join("")}</div>`;
  }

  function renderTaste(taste) {
    if (!taste.length) return "";
    return (
      `<div class="rec-taste"><span class="hint">${esc(t("rec.your_genres", "Your genres:"))}</span> ` +
      taste.map((item) => `<span class="rec-genre">${esc(item.genre)} ${item.share}%</span>`).join("") +
      `</div>`
    );
  }

  const inLanguage = (entry) => allowedLanguages(entry.languages).length > 0;

  function renderSiteSection(section) {
    const fresh = section.new.filter(inLanguage);
    const forYou = section.for_you.filter(inLanguage);
    const soon = watchlistOn ? section.soon : [];
    const hidden = section.new.length + section.for_you.length - fresh.length - forYou.length;
    const body =
      group(t("rec.section_new", "New"), fresh, (entry) => renderCard(entry, false)) +
      group(t("rec.section_for_you", "For you"), forYou, (entry) => renderCard(entry, false)) +
      group(t("rec.section_soon", "Coming soon"), soon, (entry) => renderCard(entry, true));
    const hiddenNote = hidden
      ? `<p class="hint">${esc(t("rec.hidden_language", "{n} only out in other languages are hidden.", { n: hidden }))}</p>`
      : "";
    const shown = fresh.length + forYou.length + soon.length;
    const counts = t("rec.library_count", "{library_read} of {library} library titles read", section.counts);
    return `
      <section class="missing-section" data-section="${section.key}" data-count="${shown}">
        <h2 class="missing-section-title">${esc(SITE_TITLES[section.key]())}</h2>
        <div class="hint">${esc(counts)}</div>
        ${renderTaste(section.taste)}
        ${body || message(t("rec.none", "No recommendations right now."))}
        ${hiddenNote}
      </section>`;
  }

  function hiddenMovies(movies, english) {
    const hidden = movies.hidden || {};
    const notes = [];
    if (english) notes.push(t("rec.hidden_english", "{n} English-only movies are hidden.", { n: english }));
    if (hidden.off_taste) notes.push(t("rec.hidden_off_taste", "{n} movies outside your genres are hidden.", { n: hidden.off_taste }));
    if (hidden.low_rated)
      notes.push(t("rec.hidden_low_rated", "{n} movies rated below {min} are hidden.", { n: hidden.low_rated, min: movies.min_rating }));
    return notes.length ? `<p class="hint">${esc(notes.join(" "))}</p>` : "";
  }

  const inGerman = (movie) => !(movie.english && germanOnly());

  function renderMovies(movies, running) {
    const fresh = movies.new.filter(inGerman);
    const forYou = movies.for_you.filter(inGerman);
    const count = fresh.length + forYou.length;
    const english = movies.new.length + movies.for_you.length - count;
    const body =
      group(t("rec.section_new", "New"), fresh, renderMovie) +
      group(t("rec.section_for_you", "For you"), forYou, renderMovie);
    const hint = movies.library
      ? t("rec.movies_library", "Ranked by the genres of your {n} movies in Jellyfin.", { n: movies.library })
      : t("rec.movies_no_taste", "Connect Jellyfin in the settings to rank movies by the genres of your movies.");
    return `
      <section class="missing-section" data-section="movies" data-count="${count}">
        <h2 class="missing-section-title">${esc(SITE_TITLES.movies())} <span class="missing-section-count">${count}</span></h2>
        <div class="hint">${esc(hint)} ${esc(t("rec.movies_open", "Movies are opened and downloaded as usual."))}</div>
        ${renderTaste(movies.taste || [])}
        ${body || message(
          running
            ? t("rec.waiting", "Nothing found so far, still looking.")
            : t("rec.no_movies", "No new movies that are not in your library.")
        )}
        ${hiddenMovies(movies, english)}
      </section>`;
  }


  const WATCH_STATUS = {
    waiting: () => t("rec.watch_waiting", "No episode yet"),
    other_language: (detail) => t("rec.watch_other", "Out, but only in {languages}", { languages: detail }),
    error: (detail) => t("rec.watch_error", "Could not be checked: {error}", { error: detail })
  };

  function renderWatchlist(entries) {
    watchBox.hidden = !watchlistOn;
    if (!watchlistOn) return;
    watchBox.querySelector("[data-count]").textContent = entries.length;
    watchBox.querySelector("[data-rows]").innerHTML = entries.length
      ? entries
          .map((entry) => {
            const status = (WATCH_STATUS[entry.status] || WATCH_STATUS.waiting)(entry.detail);
            const checked = entry.checked_at
              ? ` · ${t("missing.checked", "checked {ago}", { ago: timeAgo(entry.checked_at) })}`
              : "";
            return `
            <div class="exclude-result" data-url="${esc(entry.series_url)}">
              <span class="exclude-result-title">
                <a href="${esc(detailsLink(entry.series_url))}">${esc(entry.title || entry.series_url)}</a>
                · ${esc(entry.language)} · ${esc(status)}${esc(checked)}
              </span>
              <select data-language>${languageOptions(ALL_LANGUAGES, entry.language, true)}</select>
              <button class="btn btn-ghost" data-unwatch>${esc(t("common.remove", "Remove"))}</button>
            </div>`;
          })
          .join("")
      : message(t("rec.watch_empty", "Nothing on the watchlist."));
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
    catalogue: () => t("rec.phase_catalogue", "Reading the site's lists"),
    candidates: () => t("rec.phase_candidates", "Reading series pages"),
    movies: () => t("rec.phase_movies", "Reading the movie sites"),
    movie_pages: () => t("rec.phase_movie_pages", "Reading genres and ratings of the movies")
  };

  function renderStatus(scan) {
    const parts = [];
    if (scan.running) {
      const site = SITE_TITLES[scan.site] ? `${SITE_TITLES[scan.site]()}: ` : "";
      const phase = PHASES[scan.phase] ? PHASES[scan.phase]() : "";
      const progress = scan.total ? ` ${scan.done} / ${scan.total}` : "";
      parts.push(site + phase + progress + (scan.current ? ` · ${scan.current}` : ""));
    } else if (scan.finished_at) {
      parts.push(t("rec.scanned", "Last looked {ago}", { ago: timeAgo(scan.finished_at) }));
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
    lastData = data;
    watchlistOn = data.watchlist_enabled;
    renderStatus(data.scan);
    const html =
      data.sections.map(renderSiteSection).join("") + renderMovies(data.movies || { new: [], for_you: [], taste: [] }, data.scan.running);
    const never = !data.scan.running && !data.scan.finished_at;
    list.innerHTML = never
      ? message(t("rec.never", "Not looked yet. Press \"Look again\"."))
      : html ||
      message(
        data.scan.running
          ? t("rec.waiting", "Nothing found so far, still looking.")
          : t("rec.none", "No recommendations right now.")
      );
    tabs.update(list);
    renderWatchlist(data.watchlist || []);
    renderDismissed(data.dismissed || []);
  }

  languageSwitch(document.getElementById("recLanguage"), () => lastData && render(lastData));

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
      renderStatus(scan);
      follow(scan);
    }
  }

  async function scan(force) {
    try {
      const status = await apiSend("/api/recommendations/scan", "POST", { force });
      renderStatus(status);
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

  async function watch(card, button) {
    button.disabled = true;
    try {
      await apiSend("/api/watchlist", "POST", {
        url: card.dataset.url,
        language: card.querySelector("[data-language]").value,
        title: card.dataset.title
      });
      showToast(t("rec.watched_toast", "On the watchlist"));
      follow(await load());
    } catch (error) {
      showToast(error.message);
      button.disabled = false;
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
    else if (action.dataset.action === "watch") watch(card, action);
    else if (action.dataset.action === "dismiss") dismiss(card);
  });

  watchBox.addEventListener("click", async (event) => {
    const check = event.target.closest("[data-watch-check]");
    if (check) {
      try {
        await apiSend("/api/watchlist/check", "POST", {});
        showToast(t("rec.watch_checking", "Checking the watchlist in the background"));
      } catch (error) {
        showToast(error.message);
      }
      return;
    }
    const row = event.target.closest("[data-url]");
    if (!row || !event.target.closest("[data-unwatch]")) return;
    try {
      await apiSend("/api/watchlist", "DELETE", { url: row.dataset.url });
      follow(await load());
    } catch (error) {
      showToast(error.message);
    }
  });

  watchBox.addEventListener("change", async (event) => {
    const select = event.target.closest("[data-language]");
    const row = event.target.closest("[data-url]");
    if (!select || !row) return;
    try {
      await apiSend("/api/watchlist", "POST", { url: row.dataset.url, language: select.value });
      follow(await load());
    } catch (error) {
      showToast(error.message);
    }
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
  load().then(follow);
})();
