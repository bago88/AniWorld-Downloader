/* Home page: site switch, search, browse rows and the download modal. */

(function () {
  const el = (id) => document.getElementById(id);

  const searchInput = el("searchInput");
  const searchBtn = el("searchBtn");
  const randomBtn = el("randomBtn");
  const searchSpinner = el("searchSpinner");
  const resultsGrid = el("results");
  const browse = el("browse");
  const genreBar = el("genreBar");
  const genreList = el("genreList");
  const genreMore = el("genreMore");
  const genreMoreBtn = el("genreMoreBtn");

  const seriesOverlay = el("seriesOverlay");
  const seriesLoading = el("seriesLoading");
  const seriesContent = el("seriesContent");
  const languageSelect = el("languageSelect");
  const providerSelect = el("providerSelect");
  const languageProviderRow = el("languageProviderRow");
  const mangaFireRow = el("mangaFireRow");
  const customPathRow = el("customPathRow");
  const customPathSelect = el("customPathSelect");
  const autosyncRow = el("autosyncRow");
  const autosyncExclude = el("autosyncExclude");
  const accordion = el("seasonAccordion");
  const episodeSpinner = el("episodeSpinner");
  const selectAll = el("selectAll");
  const downloadSelectedBtn = el("downloadSelectedBtn");
  const downloadAllBtn = el("downloadAllBtn");
  const downloadMissingBtn = el("downloadMissingBtn");
  const downloadButtons = [downloadSelectedBtn, downloadMissingBtn, downloadAllBtn];

  const thumb = el("segmentedThumb");
  const siteButtons = Array.from(document.querySelectorAll(".segmented-btn"));

  // Browse rows are cached per process on the server, refresh occasionally here
  const BROWSE_REFRESH_MS = 300000;
  // Browser verification can take longer than a normal HTTP request.
  const MOFLIX_TIMEOUT_MS = 120000;

  const SEARCH_PLACEHOLDERS = {
    aniworld: "Search AniWorld...",
    sto: "Search SerienStream...",
    burningseries: "Search BurningSeries...",
    megakino: "Search MegaKino...",
    moflix: "Search Moflix...",
    kinox: "Search Kinox...",
    filmpalast: "Search FilmPalast...",
    filmo: "Search Filmo...",
    htv: "Search Hanime...",
    hentaitv: "Search HentaiTV...",
    hentaihaven: "Search HentaiHaven...",
    mangafire: "Search MangaFire..."
  };

  const LANGUAGE_BADGES = {
    "German Dub": { flags: ["de"], text: "Dub", css: "badge-german-dub" },
    "German Sub": { flags: ["jp", "de"], text: "Sub", css: "badge-german-sub" },
    "English Dub": { flags: ["gb"], text: "Dub", css: "badge-english-dub" },
    "English Sub": { flags: ["jp", "gb"], text: "Sub", css: "badge-english-sub" },
    Japanese: { flags: ["jp"], text: "Dub", css: "badge-german-dub" }
  };

  const MOVIE_SITES = ["megakino", "moflix", "kinox", "filmpalast", "filmo"];

  // The series name a film's parts share: "Fast & Furious 6 (2013)" ->
  // "Fast & Furious", "John Wick: Kapitel 4" -> "John Wick"
  function franchiseName(title) {
    let name = title.replace(/\s*[([].*$/, "");
    // "Harry Potter und der Stein der Weisen", "Indiana Jones and the ..."
    name = name.split(/\s*:\s*|\s+[-\u2013\u2014]\s+|\s+(?:und|and)\s+(?:der|die|das|the)\s+/i)[0];
    name = name.replace(/\s+(?:teil|part|kapitel|chapter|vol\.?|volume)\s*\S+$/i, "");
    name = name.replace(/\s+(?:\d{1,2}|[IVX]{1,4})$/, "");
    return name.trim() || title;
  }

  // Any site can be switched off in the settings, so the page opens on the
  // first tab that is actually there rather than on a fixed one
  const firstSite = () => (siteButtons[0] ? siteButtons[0].dataset.site : "aniworld");

  let currentSite = firstSite();
  let downloadedFolders = [];
  let downloadedKeys = new Set();
  let customPaths = [];

  // Open series state
  let openToken = 0;
  let seriesUrl = "";
  let seriesTitle = "";
  let seasons = [];
  let episodeCache = {};
  let episodeLoads = {};
  let availableProviders = null;

  // Sites that stream from their own player with a single track, so there is
  // no language or hoster to choose
  const FIXED_STREAMS = {
    "hanime.tv": { language: "Japanese", provider: "HanimeTV" },
    "hentai.tv": { language: "English Sub", provider: "HentaiTV" },
    "hentaihaven.xxx": { language: "English Sub", provider: "HentaiHaven" }
  };

  function fixedStream(url) {
    try {
      return FIXED_STREAMS[new URL(url).hostname.replace(/^www\./, "")] || null;
    } catch (e) {
      return null;
    }
  }

  const isMangaFire = (url) => url.includes("mangafire.to/");

  /* ===== Site switch ===== */
  function moveThumb() {
    const active = siteButtons.find((btn) => btn.classList.contains("active"));
    if (!active || !thumb) return;
    thumb.style.width = `${active.offsetWidth}px`;
    // offsetLeft already starts inside the track padding, same origin as the
    // thumb, so it goes straight in without correcting for the padding
    thumb.style.transform = `translateX(${active.offsetLeft}px)`;
  }

  function switchSite(site) {
    currentSite = site;
    document.body.dataset.site = site;
    siteButtons.forEach((btn) => btn.classList.toggle("active", btn.dataset.site === site));
    moveThumb();
    searchInput.placeholder = SEARCH_PLACEHOLDERS[site] || "Search...";
    randomBtn.hidden = site !== "aniworld";
    resultsGrid.innerHTML = "";
    searchInput.value = "";
    resetGenre();
    updateGenreBar();
    showBrowseRows();
  }

  siteButtons.forEach((btn) => {
    btn.addEventListener("click", () => switchSite(btn.dataset.site));
  });
  window.addEventListener("resize", moveThumb);
  // The buttons are measured before Inter is done loading, so they grow a
  // couple of pixels afterwards and the thumb would stay at the old width
  if (document.fonts) document.fonts.ready.then(moveThumb);

  /* ===== Browse rows ===== */
  const browseState = {};

  function visibleSections() {
    return Array.from(browse.querySelectorAll(".browse-section")).filter((section) =>
      section.dataset.sites.split(",").includes(currentSite)
    );
  }

  function showBrowseRows() {
    browse.hidden = false;
    browse.querySelectorAll(".browse-section").forEach((section) => {
      section.hidden = !section.dataset.sites.split(",").includes(currentSite);
    });
    visibleSections().forEach((section) => loadRow(section));
  }

  async function loadRow(section, force) {
    const key = section.dataset.row;
    const state = browseState[key] || (browseState[key] = { loadedAt: 0, pending: null });
    if (state.pending) return state.pending;
    if (!force && Date.now() - state.loadedAt < BROWSE_REFRESH_MS) return;

    const grid = section.querySelector(".browse-grid");
    if (!grid.children.length) {
      grid.innerHTML = `<div class="empty-state">${t("common.loading", "Loading...")}</div>`;
    }

    state.pending = apiFetch(`/api/${key.replace(/_/g, "-")}`, {
      timeoutMs: key === "moflix_movies" ? MOFLIX_TIMEOUT_MS : undefined
    })
      .then((data) => {
        state.loadedAt = Date.now();
        state.items = data.results || [];
        renderCards(grid, rowItems(state));
        updateMore(section, state);
      })
      .catch((error) => {
        grid.innerHTML = `
          <div class="empty-state" role="alert">${esc(error.message)}</div>
          <button type="button" class="btn btn-secondary">${t("common.retry", "Try again")}</button>`;
        grid.querySelector("button").addEventListener("click", () => loadRow(section, true));
      })
      .finally(() => {
        state.pending = null;
      });
    return state.pending;
  }

  /* ===== "Load more" under a row =====
     The row shows its own items first; each click appends at least MORE_STEP
     entries that are not shown yet. A whole list (popular animes) is fetched
     once, a paged one (new animes by year, numbered movie pages) a page at a
     time, following the "next" each answer points to. */
  const MORE_STEP = 30;

  function moreBox(section) {
    return section.querySelector("[data-more]");
  }

  function rowItems(state) {
    const seen = new Set();
    return state.items.concat(state.more || []).filter((item) => {
      if (seen.has(item.url)) return false;
      seen.add(item.url);
      return true;
    }).slice(0, state.items.length + (state.moreShown || 0));
  }

  function moreLeft(state, paged) {
    if (!state.more) return true;
    if (paged && state.cursor) return true;
    return rowItems(state).length < rowItems({ ...state, moreShown: Infinity }).length;
  }

  function updateMore(section, state) {
    const box = moreBox(section);
    if (!box) return;
    box.hidden = !state.items.length || !moreLeft(state, box.dataset.paged);
  }

  function moreUrl(box, cursor) {
    const path = `/api/${box.dataset.more.replace(/_(all|more)$/, "/$1").replace(/_/g, "-")}`;
    const query = new URLSearchParams(cursor || {}).toString();
    return query ? `${path}?${query}` : path;
  }

  async function fetchMore(box, state) {
    if (!box.dataset.paged) {
      if (!state.more) state.more = (await apiFetch(moreUrl(box))).results || [];
      return;
    }
    // Pages overlap with the shelf, so keep reading until enough are new
    const wanted = rowItems({ ...state, moreShown: Infinity }).length + MORE_STEP;
    if (!state.more) {
      state.more = [];
      state.cursor = {};
    }
    while (state.cursor && rowItems({ ...state, moreShown: Infinity }).length < wanted) {
      const data = await apiFetch(moreUrl(box, state.cursor));
      state.more = state.more.concat(data.results || []);
      state.cursor = data.next;
    }
  }

  async function loadMore(section, button) {
    const state = browseState[section.dataset.row];
    if (!state || !state.items) return;
    const box = moreBox(section);
    button.disabled = true;
    try {
      await fetchMore(box, state);
      state.moreShown = (state.moreShown || 0) + MORE_STEP;
      renderCards(section.querySelector(".browse-grid"), rowItems(state));
      updateMore(section, state);
    } catch (error) {
      showToast(error.message);
    } finally {
      button.disabled = false;
    }
  }

  browse.addEventListener("click", (event) => {
    const button = event.target.closest("[data-more] button");
    if (button) loadMore(button.closest(".browse-section"), button);
  });

  /* This has to stay the same rule as folder_matches_title on the server, or
     the badge on a card and the ticks inside it end up disagreeing. */
  const DECORATION_OPENERS = "([{";
  const DECORATION_SEPARATORS = "-\u2013\u2014_~.";

  // What the short labels of release names mean, for the badge's tooltip
  function qualityHint(label) {
    const hints = {
      CAM: t("quality_hint.cam", "CAM: filmed with a camera in the cinema. Shaky picture, room sound, often heads in the frame."),
      TS: t("quality_hint.ts", "TS (telesync): filmed in the cinema, sound taken straight from the projection. Weak picture, usable sound."),
      TC: t("quality_hint.tc", "TC (telecine): copied from the film reel. Better than TS, still far from a proper release."),
      "2160p": t("quality_hint.2160p", "2160p: 4K Ultra HD."),
      "1080p": t("quality_hint.1080p", "1080p: Full HD."),
      "720p": t("quality_hint.720p", "720p: HD."),
      "480p": t("quality_hint.480p", "480p: SD, DVD quality.")
    };
    return hints[label] || label;
  }

  function normalizeTitle(value) {
    return decodeEntities(value || "")
      .replace(/[\u2018\u2019]/g, "'")
      .replace(/[\u201C\u201D]/g, '"')
      // sites mark a version in the title: "John Wick Kapitel 3 *ENGLISH*"
      .replace(/\*[^*]*\*/g, "")
      // hand-named libraries write "Title: Subtitle" as "Title - Subtitle"
      .replace(/\s+[-\u2013\u2014]\s+(?=[^\d(\[{])/g, " ")
      // the downloader strips these from folder names
      .replace(/[<>:"/\\|?*]/g, "")
      .toLowerCase()
      .replace(/\s+/g, " ")
      .trim();
  }

  // Same rules as media.title_key: the words of a title, order aside
  const ROMAN = { i: 1, ii: 2, iii: 3, iv: 4, v: 5, vi: 6, vii: 7, viii: 8, ix: 9, x: 10, xi: 11, xii: 12 };
  const FILLER_WORDS = new Set(["a", "story"]);

  function titleKey(value) {
    const text = decodeEntities(value || "")
      .replace(/[\u2018\u2019]/g, "'")
      .replace(/[\u201C\u201D]/g, '"')
      .replace(/(\s*[(\[][^)\]]*[)\]])+\s*$/, "")
      .replace(/\*[^*]*\*/g, "")
      .toLowerCase()
      .replace(/&/g, " and ");
    const written = text.match(/[\p{L}\p{N}]+/gu) || [];
    const words = written.map((word) => (word in ROMAN ? String(ROMAN[word]) : word));
    const kept = [];
    for (let index = 0; index < words.length; index++) {
      if (words[index] === "episode" && /^\d+$/.test(words[index + 1] || "")) {
        index++;
        continue;
      }
      // a part number in front of a subtitle: "Jurassic World 2: Das gefallene Königreich"
      // (digits as written only: "Creed III: Rocky's Legacy" is not "Creed - Rocky's Legacy")
      if (index > 0 && index < words.length - 1 && /^\d{1,2}$/.test(written[index])) continue;
      if (!FILLER_WORDS.has(words[index])) kept.push(words[index]);
    }
    return kept.sort().join(" ");
  }

  function isDecoration(rest) {
    if (!rest) return true;
    if (DECORATION_OPENERS.includes(rest[0])) return true;
    if (DECORATION_SEPARATORS.includes(rest[0])) {
      const tail = rest.slice(1).trimStart();
      return Boolean(tail) && (/[0-9]/.test(tail[0]) || DECORATION_OPENERS.includes(tail[0]));
    }
    return false;
  }

  function isDownloaded(title) {
    const normalized = normalizeTitle(title);
    if (!normalized) return false;
    if (downloadedKeys.has(titleKey(title))) return true;
    return downloadedFolders.some((folder) => {
      const name = normalizeTitle(folder);
      if (!name.startsWith(normalized)) return false;
      return isDecoration(name.slice(normalized.length).trimStart());
    });
  }

  function renderCards(grid, items) {
    if (!items.length) {
      grid.innerHTML = `<div class="empty-state">${t("index.no_results", "No results found.")}</div>`;
      return;
    }

    grid.innerHTML = items
      .map((item) => {
        const title = decodeEntities(item.title);
        const badge = isDownloaded(title)
          ? '<span class="downloaded-badge">&#10003;</span>'
          : isWatched(item.url)
            ? watchedBadge()
            : "";
        const subtitle = item.genre
          ? `<div class="subtitle">${esc(item.genre)}</div>`
          : "";
        const quality = item.quality
          ? `<span class="quality-badge" title="${esc(qualityHint(item.quality))}">${esc(item.quality)}</span>`
          : "";
        return `
          <div class="poster-card" data-url="${esc(item.url)}">
            ${badge}
            ${quality}
            <img src="${esc(item.poster_url || "")}" alt="" loading="lazy" />
            <div class="info">
              <div class="title" title="${esc(title)}">${esc(title)}</div>
              ${subtitle}
            </div>
          </div>`;
      })
      .join("");
    queueImdbCheck(grid);
  }

  /* Sites list some series under another name than the folder on disk; the
     server compares the IMDb id on the series page instead. Cards rendered
     close together go in one request. */
  const imdbMatch = Boolean(document.getElementById("homeRoot")?.dataset.imdbMatch);
  const IMDB_SITES = /^https?:\/\/(www\.)?(aniworld\.to|s\.to|serienstream\.[a-z]+|186\.2\.175\.5)\//i;
  const imdbPending = new Set();
  let imdbTimer = null;

  function queueImdbCheck(grid) {
    if (!imdbMatch) return;
    grid.querySelectorAll(".poster-card:not(.imdb-checked)").forEach((card) => {
      card.classList.add("imdb-checked");
      if (!card.querySelector(".downloaded-badge") && IMDB_SITES.test(card.dataset.url || "")) {
        imdbPending.add(card.dataset.url);
      }
    });
    clearTimeout(imdbTimer);
    if (imdbPending.size) imdbTimer = setTimeout(sendImdbCheck, 300);
  }

  async function sendImdbCheck() {
    const urls = [...imdbPending];
    imdbPending.clear();
    let owned = [];
    try {
      owned = (await apiSend("/api/owned-by-imdb", "POST", { urls }, { timeoutMs: 120000 })).owned || [];
    } catch (e) {
      return;
    }
    const found = new Set(owned);
    document.querySelectorAll(".poster-card").forEach((card) => {
      if (found.has(card.dataset.url) && !card.querySelector(".downloaded-badge")) {
        card.querySelector(".watched-badge")?.remove();
        card.insertAdjacentHTML("afterbegin", '<span class="downloaded-badge">&#10003;</span>');
      }
    });
  }

  /* Series on the watchlist get a yellow check until they are on disk */
  let watchedSeries = new Set();

  // aniworld.to/anime/stream/<slug>/staffel-1 and s.to/serie/<slug> name the same series
  function seriesKey(url) {
    const match = /\/\/(?:www\.)?([^/]+)\/(anime|serie)\/(?:stream\/)?([^/?#]+)/i.exec(url || "");
    if (!match) return "";
    const site = /aniworld/i.test(match[1]) ? "aniworld" : "sto";
    return `${site}/${match[3].toLowerCase()}`;
  }

  function isWatched(url) {
    const key = seriesKey(url);
    return Boolean(key) && watchedSeries.has(key);
  }

  function watchedBadge() {
    const label = esc(t("rec.watchlist", "On the watchlist"));
    return `<span class="watched-badge" title="${label}" aria-label="${label}">&#10003;</span>`;
  }

  function markWatchedCards() {
    document.querySelectorAll(".poster-card").forEach((card) => {
      if (card.querySelector(".downloaded-badge, .watched-badge")) return;
      if (isWatched(card.dataset.url)) card.insertAdjacentHTML("afterbegin", watchedBadge());
    });
  }

  async function loadWatchedSeries() {
    if (!window.WATCHLIST_ENABLED) return;
    try {
      const data = await apiFetch("/api/watchlist");
      watchedSeries = new Set((data.entries || []).map((entry) => seriesKey(entry.series_url)).filter(Boolean));
    } catch (e) {
      return;
    }
    markWatchedCards();
  }

  function showWatchState() {
    const watched = isWatched(seriesUrl);
    watchSeriesBtn.disabled = watched;
    watchSeriesBtn.textContent = watched
      ? t("rec.watchlist", "On the watchlist")
      : t("index.watch", "Watch for it");
  }

  document.addEventListener("click", (event) => {
    const card = event.target.closest(".poster-card");
    if (card && card.dataset.url) openSeries(card.dataset.url);
  });

  /* ===== Genres =====
     Every site that has genre pages of its own gets the chip bar, GENRE_SITES
     says which those are. Picking a genre takes over the results grid so the
     chips stay reachable and you can hop straight to the next one. */
  const genreChips = {};
  let activeGenre = null;
  let activeGenreSite = null;
  let genrePage = 1;
  let genreItems = [];
  let genreLoading = false;

  function updateGenreBar() {
    genreList.innerHTML = "";
    genreBar.hidden = !(window.GENRE_SITES || []).includes(currentSite);
    if (!genreBar.hidden) loadGenres(currentSite);
  }

  async function loadGenres(site) {
    if (genreChips[site]) {
      genreList.innerHTML = genreChips[site];
      return;
    }

    genreList.innerHTML =
      `<span class="genre-hint">${t("common.loading", "Loading...")}</span>`;
    try {
      const data = await apiFetch(`/api/genres?site=${encodeURIComponent(site)}`);
      genreChips[site] = (data.genres || [])
        .map(
          (genre) =>
            `<button type="button" class="genre-chip" role="listitem"
               data-slug="${esc(genre.slug)}">${esc(genre.name)}</button>`
        )
        .join("");
    } catch (error) {
      // the bar is a shortcut, not the only way in, so it steps aside quietly
      if (site === currentSite) {
        genreList.innerHTML = "";
        genreBar.hidden = true;
      }
      return;
    }
    // a slow list can land after the user already moved on to another site
    if (site === currentSite) genreList.innerHTML = genreChips[site];
  }

  function resetGenre() {
    activeGenre = null;
    activeGenreSite = null;
    genreItems = [];
    genreMore.hidden = true;
    genreList
      .querySelectorAll(".genre-chip.active")
      .forEach((chip) => chip.classList.remove("active"));
  }

  // Back to the site's default view: no genre open, chips and browse rows back
  function clearGenre() {
    resetGenre();
    resultsGrid.innerHTML = "";
    updateGenreBar();
    showBrowseRows();
  }

  genreList.addEventListener("click", (event) => {
    const chip = event.target.closest(".genre-chip");
    if (!chip) return;
    // clicking the open genre again goes back to the browse rows
    if (chip.dataset.slug === activeGenre) {
      clearGenre();
      return;
    }
    resetGenre();
    activeGenre = chip.dataset.slug;
    activeGenreSite = currentSite;
    chip.classList.add("active");
    searchInput.value = "";
    browse.hidden = true;
    resultsGrid.innerHTML = "";
    loadGenrePage(1);
  });

  genreMoreBtn.addEventListener("click", () => loadGenrePage(genrePage + 1));

  async function loadGenrePage(page) {
    if (genreLoading || !activeGenre) return;
    const slug = activeGenre;
    const site = activeGenreSite;
    genreLoading = true;
    genreMoreBtn.disabled = true;
    if (page === 1) searchSpinner.classList.add("active");

    try {
      const data = await apiFetch(
        `/api/genre?site=${encodeURIComponent(site)}` +
          `&slug=${encodeURIComponent(slug)}&page=${page}`
      );
      // a slow page 1 can land after the user already picked another genre
      if (slug !== activeGenre || site !== activeGenreSite) return;
      genrePage = page;
      genreItems = genreItems.concat(data.results || []);
      renderCards(resultsGrid, genreItems);
      // serienstream and burningseries list no posters, fill them in per card
      loadMissingPosters();
      genreMore.hidden = !data.has_more;
    } catch (error) {
      showToast(`${t("browse.genre_failed", "Could not load genre")}: ${error.message}`);
      if (page === 1) clearGenre();
    } finally {
      genreLoading = false;
      genreMoreBtn.disabled = false;
      searchSpinner.classList.remove("active");
    }
  }

  /* ===== Search ===== */
  async function doSearch() {
    const keyword = searchInput.value.trim();
    // submitting an empty box is the way back out of a search
    if (!keyword) {
      clearGenre();
      return;
    }

    resetGenre();
    // the chips discover what a site has, a hit list is not that, so they go
    // with the browse rows and come back with them
    genreBar.hidden = true;
    searchBtn.disabled = true;
    searchSpinner.classList.add("active");
    resultsGrid.innerHTML = "";
    browse.hidden = true;

    try {
      const data = await apiSend("/api/search", "POST", { keyword, site: currentSite }, {
        timeoutMs: currentSite === "moflix" ? MOFLIX_TIMEOUT_MS : undefined
      });
      renderCards(resultsGrid, data.results || []);
      loadMissingPosters();
    } catch (error) {
      showToast(`${t("index.search_failed", "Search failed")}: ${error.message}`);
    } finally {
      searchBtn.disabled = false;
      searchSpinner.classList.remove("active");
    }
  }

  // serienstream and burningseries give no posters, fetch them per card. One
  // request per card is enough of a round trip to keep the answers around: a
  // genre's "Load more" re-renders every card that is already on screen.
  const posterCache = {};

  function loadMissingPosters() {
    resultsGrid.querySelectorAll(".poster-card").forEach(async (card) => {
      const image = card.querySelector("img");
      if (image.getAttribute("src")) return;
      const url = card.dataset.url;
      if (posterCache[url]) {
        image.src = posterCache[url];
        return;
      }
      try {
        const data = await apiFetch(`/api/series?url=${encodeURIComponent(url)}`);
        if (data.poster_url) {
          posterCache[url] = data.poster_url;
          image.src = data.poster_url;
        }
      } catch (e) {
        /* a missing poster is not worth reporting */
      }
    });
  }

  searchBtn.addEventListener("click", doSearch);
  searchInput.addEventListener("keydown", (event) => {
    if (event.key === "Enter") doSearch();
  });

  randomBtn.addEventListener("click", async () => {
    randomBtn.disabled = true;
    try {
      const data = await apiFetch(`/api/random?site=${currentSite}`);
      openSeries(data.url);
    } catch (error) {
      showToast(error.message);
    } finally {
      randomBtn.disabled = false;
    }
  });

  /* ===== Custom paths ===== */
  async function loadCustomPaths() {
    try {
      const data = await apiFetch("/api/custom-paths");
      customPaths = data.paths || [];
    } catch (e) {
      customPaths = [];
    }

    customPathRow.hidden = customPaths.length === 0;
    customPathSelect.innerHTML = `<option value="">${t("index.default", "Default")}</option>`;
    customPaths.forEach((path) => {
      const option = document.createElement("option");
      option.value = String(path.id);
      option.textContent = path.name;
      customPathSelect.appendChild(option);
    });

    // Pre-select a path that was marked as the default for this site
    const preferred = customPaths.find((path) =>
      (path.default_sites || "").split(",").includes(currentSite)
    );
    customPathSelect.value = preferred ? String(preferred.id) : "";
  }

  async function loadDownloadedFolders() {
    try {
      const data = await apiFetch("/api/downloaded-folders");
      downloadedFolders = data.folders || [];
    } catch (e) {
      downloadedFolders = [];
    }
    downloadedKeys = new Set(downloadedFolders.map(titleKey).filter(Boolean));
  }

  /* ===== Series modal ===== */
  // Skeleton while loading, real content only once everything is in
  function showSkeleton(loading) {
    seriesLoading.hidden = !loading;
    seriesContent.hidden = loading;
  }

  function resetModal() {
    el("seriesPoster").removeAttribute("src");
    el("seriesTitle").textContent = "";
    el("seriesGenres").textContent = "";
    el("seriesYear").textContent = "";
    el("seriesDesc").textContent = "";
    accordion.innerHTML = "";
    selectAll.checked = false;
    episodeCache = {};
    episodeLoads = {};
    availableProviders = null;
    seriesIsAnime = false;
  }

  // AniWorld is all anime; elsewhere a title counts as anime when the site
  // files it under that genre
  let seriesIsAnime = false;

  function preferredLanguage() {
    const anime = currentSite === "aniworld" || seriesIsAnime;
    return (anime && window.ANIME_LANGUAGE) || window.DEFAULT_LANGUAGE;
  }

  // The preferred language when offered, else the other German one
  function selectPreferred(visible) {
    const order = [preferredLanguage(), "German Sub", "German Dub"];
    const pick = order.find((language) => visible.includes(language));
    if (pick) languageSelect.value = pick;
    else if (visible.length) languageSelect.value = visible[0];
  }

  function rebuildLanguageOptions() {
    const languages = (
      window.SITE_LANGUAGES[currentSite] || window.SITE_LANGUAGES.aniworld
    ).filter((language) => !(window.ENGLISH_SUB_DISABLED && language === "English Sub"));
    languageSelect.innerHTML = languages
      .map((language) => `<option value="${esc(language)}">${esc(language)}</option>`)
      .join("");
    selectPreferred(languages);
  }

  function fillProviderSelect(providers) {
    providerSelect.innerHTML = providers
      .map((name) => `<option value="${esc(name)}">${esc(name)}</option>`)
      .join("");
    providerSelect.value = providers.includes("VOE") ? "VOE" : providers[0] || "";
  }

  function updateProviderSelect() {
    const forLanguage = availableProviders && availableProviders[languageSelect.value];
    if (forLanguage && forLanguage.length) {
      fillProviderSelect(forLanguage);
    } else if (!["megakino", "moflix"].includes(currentSite)) {
      fillProviderSelect(window.STATIC_PROVIDERS);
    } else {
      providerSelect.innerHTML = "";
    }
  }

  // Hide language options the title does not actually offer: every language
  // any season lists, plus the first episode's. Can be switched off in the
  // settings.
  function restrictLanguages() {
    if (window.SHOW_ALL_LANGUAGES) return;
    const offered = new Set(Object.keys(availableProviders || {}));
    seasons.forEach((season) => (season.languages || []).forEach((l) => offered.add(l)));
    if (!offered.size) return;

    const previous = languageSelect.value;
    Array.from(languageSelect.options).forEach((option) => {
      option.hidden = !offered.has(option.value);
    });

    const visible = Array.from(languageSelect.options)
      .filter((option) => !option.hidden)
      .map((option) => option.value);
    if (!visible.includes(previous)) selectPreferred(visible);
  }

  async function fetchProviders(episodeUrl) {
    try {
      const data = await apiFetch(`/api/providers?url=${encodeURIComponent(episodeUrl)}`);
      availableProviders = data.providers || null;
      restrictLanguages();
      updateProviderSelect();
    } catch (e) {
      // keep the static provider list when the probe fails
    }
  }

  languageSelect.addEventListener("change", updateProviderSelect);

  const watchSeriesBtn = el("watchSeriesBtn");
  watchSeriesBtn.addEventListener("click", async () => {
    watchSeriesBtn.disabled = true;
    try {
      await apiSend("/api/watchlist", "POST", {
        url: seriesUrl,
        language: languageSelect.value || window.DEFAULT_LANGUAGE,
        title: seriesTitle
      });
      showToast(t("rec.watched_toast", "On the watchlist"));
      watchedSeries.add(seriesKey(seriesUrl));
      showWatchState();
      markWatchedCards();
    } catch (error) {
      showToast(error.message);
      watchSeriesBtn.disabled = false;
    }
  });

  async function openSeries(url) {
    const token = ++openToken;
    seriesUrl = url;
    seriesTitle = "";
    resetModal();
    showSkeleton(true);
    openModal("seriesOverlay");

    const fixed = fixedStream(url);
    const manga = isMangaFire(url);
    languageProviderRow.hidden = Boolean(fixed) || manga;
    resetSizeEstimate(!window.SIZE_ESTIMATE_ENABLED || Boolean(fixed) || manga);
    mangaFireRow.hidden = !manga;
    // Only these sites report which episodes are already on disk
    downloadMissingBtn.hidden = !["aniworld", "sto"].includes(currentSite);
    watchSeriesBtn.hidden = !(window.WATCHLIST_ENABLED && ["aniworld", "sto"].includes(currentSite));
    showWatchState();
    if (!fixed && !manga) {
      rebuildLanguageOptions();
      fillProviderSelect(["megakino", "moflix"].includes(currentSite) ? [] : window.STATIC_PROVIDERS);
    }
    loadCustomPaths();
    loadAutosyncExclusion(url);

    try {
      const [series, seasonData] = await Promise.all([
        apiFetch(`/api/series?url=${encodeURIComponent(url)}`),
        apiFetch(`/api/seasons?url=${encodeURIComponent(url)}${manga ? `&mangafire_format=${encodeURIComponent(el("mangaFireFormat").value)}` : ""}`)
      ]);
      if (token !== openToken) return;

      seriesTitle = series.title || "Unknown";
      el("seriesTitle").innerHTML = `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${esc(seriesTitle)}</a>`;
      if (series.poster_url) el("seriesPoster").src = series.poster_url;
      el("seriesGenres").textContent = (series.genres || []).join(", ");
      seriesIsAnime = (series.genres || []).some((genre) => /^anime$/i.test(genre));
      if (seriesIsAnime && !fixed && !manga) {
        selectPreferred(Array.from(languageSelect.options).map((option) => option.value));
      }
      el("seriesYear").textContent = series.release_year || "";
      const moreParts = el("seriesMoreParts");
      moreParts.hidden = !MOVIE_SITES.includes(currentSite);
      moreParts.dataset.keyword = franchiseName(seriesTitle);
      const qualityBox = el("seriesQuality");
      qualityBox.hidden = !series.quality;
      qualityBox.innerHTML = series.quality
        ? `<span class="quality-tag">${esc(series.quality)}</span> ${esc(qualityHint(series.quality))}` +
          (series.release ? `<div class="series-release">${esc(series.release)}</div>` : "")
        : "";
      el("seriesDesc").textContent = series.description || "";

      seasons = seasonData.seasons || [];
      if (!fixed && !manga) restrictLanguages();
      // Wait for the first season's episodes so the list is populated on reveal
      const firstEpisodes = await buildAccordion(token);
      if (token !== openToken) return;

      // The provider probe narrows the language/provider selects, so resolve it
      // before revealing or the dropdowns would visibly change afterwards
      if (firstEpisodes.length && !fixed && !manga) {
        await fetchProviders(firstEpisodes[0].url);
        if (token !== openToken) return;
      }

      showSkeleton(false);
    } catch (error) {
      if (token !== openToken) return;
      showSkeleton(false);
      // Leaving the modal blank would look like a hang
      el("seriesTitle").textContent = t("index.load_failed", "Failed to load title");
      el("seriesDesc").textContent = error.message;
      accordion.innerHTML = "";
      episodeSpinner.classList.remove("active");
      showToast(`${t("index.load_failed", "Failed to load title")}: ${error.message}`);
    }
  }

  el("mangaFireFormat").addEventListener("change", () => {
    if (isMangaFire(seriesUrl)) openSeries(seriesUrl);
  });

  // Only meaningful for aniworld and S.to titles, that is all Auto-Sync looks at
  async function loadAutosyncExclusion(url) {
    if (!autosyncRow) return;
    autosyncRow.hidden = true;
    if (!window.AUTOSYNC_ENABLED || !/aniworld\.to\/|\/\/(www\.)?(s\.to|serienstream\.\w+)\//.test(url)) return;
    try {
      const data = await apiFetch(
        `/api/autosync/excluded?url=${encodeURIComponent(url)}`
      );
      autosyncExclude.checked = Boolean(data.excluded);
      autosyncRow.hidden = false;
    } catch (e) {
      autosyncRow.hidden = true;
    }
  }

  if (autosyncExclude) {
    autosyncExclude.addEventListener("change", async () => {
      try {
        await apiSend("/api/autosync/excluded", "POST", {
          series_url: seriesUrl,
          title: seriesTitle,
          excluded: autosyncExclude.checked
        });
        showToast(
          autosyncExclude.checked
            ? t("index.autosync_excluded", "Excluded from Auto-Sync")
            : t("index.autosync_included", "Included in Auto-Sync again")
        );
      } catch (error) {
        showToast(error.message);
        autosyncExclude.checked = !autosyncExclude.checked;
      }
    });
  }

  function seasonLabel(season, count) {
    const shown = typeof count === "number" ? count : season.episode_count;
    if (currentSite === "mangafire") {
      const label = season.is_volume ? t("index.volume", "Volume") : t("index.chapter", "Chapter");
      return `${label} ${season.season_number}`;
    }
    const name = season.are_movies
      ? t("index.movies", "Movies")
      : `${t("index.season", "Season")} ${season.season_number}`;
    return typeof shown === "number" ? `${name} (${shown})` : name;
  }

  // Returns the first season's episodes so the caller can wait for them
  async function buildAccordion(token) {
    accordion.innerHTML = "";
    if (!seasons.length) {
      accordion.innerHTML = `<div class="accordion-message">${t("index.no_episodes", "No episodes available.")}</div>`;
      return [];
    }

    seasons.forEach((season, index) => {
      const section = document.createElement("div");
      section.className = "season-section";
      section.dataset.index = String(index);
      section.innerHTML = `
        <div class="season-header${index === 0 ? " expanded" : ""}">
          <span class="season-label"><span class="arrow">&#9654;</span> ${esc(seasonLabel(season))}${season.downloaded ? ' <span class="ep-done">&#10003;</span>' : ""} <span class="season-size" id="seasonSize-${index}"></span></span>
          <label class="checkbox" style="margin:0">
            <input type="checkbox" data-season-all="${index}" />
            <span>${t("index.all", "All")}</span>
          </label>
        </div>
        <div class="season-body${index === 0 ? " expanded" : ""}" id="seasonBody-${index}">
          <div class="accordion-message">${t("index.loading_episodes", "Loading episodes...")}</div>
        </div>`;
      accordion.appendChild(section);
    });

    return loadEpisodes(0, token);
  }

  /* ===== Download size estimate ===== */
  const sizeEstimateRow = el("sizeEstimateRow");
  const sizeEstimateBtn = el("sizeEstimateBtn");
  const sizeEstimateOut = el("sizeEstimateOut");
  let sizeToken = 0;

  function formatSize(bytes) {
    const gigabytes = bytes / 2 ** 30;
    if (gigabytes >= 1) {
      return `${gigabytes.toLocaleString(undefined, { maximumFractionDigits: 1 })} GB`;
    }
    return `${Math.round(bytes / 2 ** 20)} MB`;
  }

  function resetSizeEstimate(hidden) {
    sizeToken++;
    sizeEstimateRow.hidden = hidden;
    sizeEstimateBtn.disabled = false;
    sizeEstimateOut.textContent = "";
  }

  function showSeasonSize(index, text) {
    const target = el(`seasonSize-${index}`);
    if (target) target.textContent = text;
  }

  async function measureSeason(index, token) {
    const episodes = (await loadEpisodes(index)).filter((episode) => episode.released !== false && episode.url);
    if (token !== sizeToken || !episodes.length) return null;
    showSeasonSize(index, t("index.size_measuring", "measuring..."));
    const query = new URLSearchParams({
      url: episodes[0].url,
      language: languageSelect.value,
      provider: providerSelect.value
    });
    try {
      const data = await apiFetch(`/api/download-size?${query}`);
      const bytes = data.bytes * episodes.length;
      const height = data.height ? `, ${data.height}p` : "";
      showSeasonSize(index, `≈ ${formatSize(bytes)}${height}`);
      return bytes;
    } catch (error) {
      showSeasonSize(index, t("index.size_unknown", "size unknown"));
      return 0;
    }
  }

  async function estimateSizes() {
    const token = ++sizeToken;
    sizeEstimateBtn.disabled = true;
    let total = 0;
    let missed = 0;
    // One season after another: each one resolves a hoster link on the site
    for (let index = 0; index < seasons.length; index++) {
      if (token !== sizeToken) return;
      sizeEstimateOut.textContent = t("index.size_progress", "Season {n} of {total}...", {
        n: index + 1,
        total: seasons.length
      });
      const bytes = await measureSeason(index, token);
      if (bytes === 0) missed++;
      total += bytes || 0;
    }
    if (token !== sizeToken) return;
    sizeEstimateBtn.disabled = false;
    if (!total) {
      sizeEstimateOut.textContent = t("index.size_failed", "The size could not be determined.");
      return;
    }
    const partly = missed ? ` ${t("index.size_partly", "({n} without size)", { n: missed })}` : "";
    sizeEstimateOut.textContent = t("index.size_total", "Total ≈ {size}", { size: formatSize(total) }) + partly;
  }

  sizeEstimateBtn.addEventListener("click", estimateSizes);

  function episodesUrl(season) {
    let url = `/api/episodes?url=${encodeURIComponent(season.url || seriesUrl)}`;
    // HanimeTV seasons carry no URL of their own, and MangaFire needs the series
    if (!season.url || currentSite === "mangafire") {
      url += `&series_url=${encodeURIComponent(seriesUrl)}`;
    }
    return url;
  }

  function loadEpisodes(index, token = openToken) {
    if (episodeCache[index]) return Promise.resolve(episodeCache[index]);
    if (episodeLoads[index]) return episodeLoads[index];

    const season = seasons[index];
    const body = el(`seasonBody-${index}`);
    if (!season || !body) return Promise.resolve([]);

    episodeLoads[index] = apiFetch(episodesUrl(season))
      .then((data) => {
        if (token !== openToken) return [];
        const episodes = data.episodes || [];
        episodeCache[index] = episodes;
        renderEpisodes(index, episodes);
        return episodes;
      })
      .catch(() => {
        if (token === openToken) {
          body.innerHTML = `<div class="accordion-message">${t("index.episodes_failed", "Failed to load episodes.")}</div>`;
        }
        return [];
      })
      .finally(() => {
        delete episodeLoads[index];
      });

    return episodeLoads[index];
  }

  function renderBadges(labels) {
    if (!labels || !labels.length) return "";
    const badges = labels
      .map((label) => {
        const badge = LANGUAGE_BADGES[label];
        if (!badge) {
          return `<span class="lang-badge">${esc(label)}</span>`;
        }
        const flags = badge.flags
          .map((flag) => `<img src="/static/flags/${flag}.svg" alt="" aria-hidden="true" />`)
          .join("");
        return `<span class="lang-badge ${badge.css}" title="${esc(label)}">${flags}${badge.text}</span>`;
      })
      .join("");
    return `<span class="lang-badges">${badges}</span>`;
  }

  function renderEpisodes(index, episodes) {
    const body = el(`seasonBody-${index}`);
    const section = accordion.querySelector(`[data-index="${index}"]`);
    if (!body || !section) return;

    if (!episodes.length) {
      body.innerHTML = `<div class="accordion-message">${t("index.no_episodes", "No episodes available.")}</div>`;
      return;
    }

    const manga = currentSite === "mangafire";
    body.innerHTML = episodes
      .map((episode) => {
        const name = manga
          ? `${t("index.page", "Page")} ${episode.page_number}`
          : episode.title_en || episode.title_de;
        const title = name
          ? `<span class="ep-title">${esc(name)}</span>`
          : `<span class="ep-title ep-title-missing">${t("index.not_available", "[Not available]")}</span>`;
        const done = episode.downloaded ? '<span class="ep-done">&#10003;</span>' : "";
        const upcoming = episode.released === false;
        const upcomingNote = upcoming
          ? `<span class="ep-upcoming">${t("index.not_released", "not out yet")}</span>`
          : "";
        const value = manga
          ? `${episode.chapter_url || episode.url}##${episode.page_number}`
          : episode.url;
        const extra = manga
          ? ` data-chapter-url="${esc(episode.chapter_url || episode.url)}" data-page="${episode.page_number}"`
          : "";

        return `
          <div class="episode-item${upcoming ? " episode-upcoming" : ""}">
            <input type="checkbox" value="${esc(value)}" data-season="${index}"${extra}${upcoming ? " disabled" : ""} />
            <span class="ep-num">${manga ? "P" : "E"}${episode.episode_number}</span>
            ${done}
            <div class="ep-main">${title}${upcomingNote}${renderBadges(episode.available_languages)}</div>
          </div>`;
      })
      .join("");

    // Refresh the header now that the real episode count is known
    const label = section.querySelector(".season-label");
    const allDone = episodes.every(
      (episode) => episode.downloaded || episode.released === false
    );
    const size = el(`seasonSize-${index}`);
    label.innerHTML =
      `<span class="arrow">&#9654;</span> ${esc(seasonLabel(seasons[index], episodes.length))}` +
      (allDone ? ' <span class="ep-done">&#10003;</span>' : "") +
      ` <span class="season-size" id="seasonSize-${index}">${esc(size ? size.textContent : "")}</span>`;
  }

  accordion.addEventListener("click", async (event) => {
    if (event.target.closest(".checkbox")) return;
    const header = event.target.closest(".season-header");
    if (!header) return;

    const section = header.closest(".season-section");
    const index = Number(section.dataset.index);
    const body = section.querySelector(".season-body");
    if (!body.classList.contains("expanded") && !episodeCache[index]) {
      await loadEpisodes(index);
    }
    header.classList.toggle("expanded");
    body.classList.toggle("expanded");
  });

  accordion.addEventListener("change", async (event) => {
    const seasonAll = event.target.dataset.seasonAll;
    if (seasonAll !== undefined) {
      const index = Number(seasonAll);
      if (!episodeCache[index]) await loadEpisodes(index);
      el(`seasonBody-${index}`)
        .querySelectorAll("input[type=checkbox]:not(:disabled)")
        .forEach((box) => {
          box.checked = event.target.checked;
        });
    }
    syncSelectAll();
  });

  function syncSelectAll() {
    const boxes = accordion.querySelectorAll(".episode-item input[type=checkbox]:not(:disabled)");
    selectAll.checked = boxes.length > 0 && Array.from(boxes).every((box) => box.checked);
  }

  selectAll.addEventListener("change", async () => {
    if (selectAll.checked) await loadAllSeasons();
    accordion.querySelectorAll("input[type=checkbox]:not(:disabled)").forEach((box) => {
      box.checked = selectAll.checked;
    });
  });

  async function loadAllSeasons() {
    // Keep enough parallelism for a responsive modal without starting one
    // source-site request per season at the same time as a background download.
    let nextIndex = 0;
    async function worker() {
      while (nextIndex < seasons.length) {
        const index = nextIndex++;
        await loadEpisodes(index);
      }
    }
    const workerCount = Math.min(2, seasons.length);
    await Promise.all(Array.from({ length: workerCount }, () => worker()));
  }

  /* ===== Download ===== */
  function selector(all) {
    return all
      ? ".episode-item input[type=checkbox]:not(:disabled)"
      : ".episode-item input[type=checkbox]:checked:not(:disabled)";
  }

  function collectEpisodes(all) {
    const boxes = Array.from(accordion.querySelectorAll(selector(all)));
    if (currentSite !== "mangafire") return boxes.map((box) => box.value);

    // MangaFire downloads native chapters or volumes with a page selection
    const chapters = new Map();
    boxes.forEach((box) => {
      const chapter = box.dataset.chapterUrl;
      const page = Number(box.dataset.page || 0);
      if (!chapter || !page) return;
      if (!chapters.has(chapter)) chapters.set(chapter, new Set());
      chapters.get(chapter).add(page);
    });
    return Array.from(chapters.entries()).map(([url, pages]) => ({
      url,
      series_url: seriesUrl,
      selected_pages: Array.from(pages).sort((a, b) => a - b)
    }));
  }

  // Episodes without the downloaded checkmark, minus those the season list
  // says are not out in this language
  function missingEpisodes(language) {
    const missing = Object.keys(episodeCache)
      .sort((a, b) => a - b)
      .flatMap((index) => episodeCache[index])
      .filter((episode) => !episode.downloaded && episode.released !== false);
    const outIn = (episode) =>
      !Array.isArray(episode.available_languages) ||
      episode.available_languages.includes(language);
    const urls = missing.filter(outIn).map((episode) => episode.url);
    return { urls, skipped: missing.length - urls.length };
  }

  // mode: "selected", "missing" or "all"
  async function startDownload(mode) {
    downloadButtons.forEach((button) => (button.disabled = true));
    try {
      await queueEpisodes(mode);
    } finally {
      downloadButtons.forEach((button) => (button.disabled = false));
    }
  }

  async function queueEpisodes(mode) {
    if (mode !== "selected") {
      episodeSpinner.classList.add("active");
      try {
        await loadAllSeasons();
      } finally {
        episodeSpinner.classList.remove("active");
      }
    }
    // A season that failed to load would otherwise look complete
    const failed = seasons.filter((_, index) => !episodeCache[index]).length;
    if (mode === "missing" && failed) {
      showToast(
        t("index.seasons_failed", "{count} seasons could not be loaded, please try again.").replace(
          "{count}",
          failed
        )
      );
      return;
    }

    const fixed = fixedStream(seriesUrl);
    const manga = isMangaFire(seriesUrl);
    const language = fixed ? fixed.language : manga ? "MangaFire" : languageSelect.value;
    let skipped = 0;
    let episodes;
    if (mode === "missing") {
      ({ urls: episodes, skipped } = missingEpisodes(language));
    } else {
      episodes = collectEpisodes(mode === "all");
    }
    if (!episodes.length) {
      const empty = {
        all: t("index.no_episodes", "No episodes available."),
        selected: t("index.no_episodes_selected", "No episodes selected."),
        missing: t("index.nothing_missing", "Every episode is already downloaded.")
      };
      showToast(empty[mode]);
      if (skipped) showSkipped(skipped);
      return;
    }

    const body = {
      episodes,
      title: seriesTitle,
      series_url: seriesUrl,
      language,
      provider: fixed ? fixed.provider : manga ? "MangaFire" : providerSelect.value
    };
    if (manga) body.mangafire_format = el("mangaFireFormat").value;
    if (customPathSelect.value) body.custom_path_id = Number(customPathSelect.value);

    try {
      await apiSend("/api/download", "POST", body);
      showToast(t("index.queued", "Added to download queue"));
      if (skipped) showSkipped(skipped);
      if (window.refreshQueue) window.refreshQueue();
    } catch (error) {
      showToast(error.message);
    }
  }

  function showSkipped(count) {
    showToast(
      t(
        "index.missing_skipped",
        "{count} missing episodes are not out in this language and were skipped."
      ).replace("{count}", count)
    );
  }

  downloadSelectedBtn.addEventListener("click", () => startDownload("selected"));
  downloadMissingBtn.addEventListener("click", () => startDownload("missing"));
  downloadAllBtn.addEventListener("click", () => startDownload("all"));

  // One search on the same site; the downloaded badges show which parts are there
  el("seriesMoreParts").addEventListener("click", (event) => {
    closeModal("seriesOverlay");
    searchInput.value = event.currentTarget.dataset.keyword;
    doSearch();
    searchInput.scrollIntoView({ behavior: "smooth", block: "start" });
  });

  seriesOverlay.addEventListener("modal-closed", () => {
    openToken += 1;
  });

  /* ===== Boot ===== */
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) visibleSections().forEach((section) => loadRow(section));
  });

  // A queue title link lands here as /?series=..., already checked by the server
  function openLinkedSeries() {
    const linked = window.LINKED_SERIES;
    if (!linked || !siteButtons.some((btn) => btn.dataset.site === linked.site)) return false;
    history.replaceState(null, "", location.pathname);
    switchSite(linked.site);
    openSeries(linked.url);
    return true;
  }

  // The quality page searches for a better copy of a film as /?q=...&site=...
  function openLinkedSearch() {
    const params = new URLSearchParams(location.search);
    const keyword = (params.get("q") || "").trim();
    if (!keyword) return false;
    const site = siteButtons.some((btn) => btn.dataset.site === params.get("site"))
      ? params.get("site")
      : firstSite();
    history.replaceState(null, "", location.pathname);
    switchSite(site);
    searchInput.value = keyword;
    doSearch();
    return true;
  }

  loadWatchedSeries();
  loadDownloadedFolders().then(() => {
    if (!openLinkedSeries() && !openLinkedSearch()) switchSite(firstSite());
  });
})();
