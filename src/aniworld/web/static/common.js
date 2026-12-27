/* Small helpers shared by every page. */

function esc(value) {
  const node = document.createElement("div");
  node.textContent = value == null ? "" : String(value);
  return node.innerHTML;
}

// Where a queued title opens again, "" while queue title links are off
function seriesPageLink(seriesUrl) {
  if (!window.SERIES_LINK_BASE || !seriesUrl) return "";
  return `${window.SERIES_LINK_BASE}?series=${encodeURIComponent(seriesUrl)}`;
}

// Estimated time left, "~12 min" or "~3 h 10 min", never less than a minute
function etaLabel(seconds) {
  const minutes = Math.max(1, Math.ceil(seconds / 60));
  if (minutes < 60) return t("eta.minutes", "~{m} min", { m: minutes });
  return t("eta.hours", "~{h} h {m} min", { h: Math.floor(minutes / 60), m: minutes % 60 });
}

// Search results arrive HTML-escaped from the sites, decode before re-escaping
function decodeEntities(value) {
  const node = document.createElement("textarea");
  node.innerHTML = value == null ? "" : String(value);
  return node.value;
}

function showToast(message) {
  const toast = document.getElementById("toast");
  if (!toast) return;
  toast.textContent = message;
  toast.classList.add("show");
  clearTimeout(showToast._timer);
  showToast._timer = setTimeout(() => toast.classList.remove("show"), 4000);
}

/* options.timeoutMs aborts the request instead of letting it hang forever.
   A poller that never settles is worse than one that fails: the failure can be
   shown and retried, the hang just leaves the page on "Loading..." for good. */
async function apiFetch(url, options) {
  const { timeoutMs, ...init } = options || {};
  let timer = null;
  if (timeoutMs) {
    const controller = new AbortController();
    init.signal = controller.signal;
    timer = setTimeout(() => controller.abort(), timeoutMs);
  }

  let response;
  try {
    response = await fetch(url, init);
  } catch (error) {
    if (error.name === "AbortError") {
      throw new Error(t("common.timed_out", "The server did not answer in time"));
    }
    throw error;
  } finally {
    if (timer) clearTimeout(timer);
  }

  let data = null;
  try {
    data = await response.json();
  } catch (e) {
    data = null;
  }
  if (!response.ok) {
    const message = (data && data.error) || `Request failed (${response.status})`;
    throw new Error(message);
  }
  return data || {};
}

function apiSend(url, method, body, options) {
  return apiFetch(url, {
    ...options,
    method: method,
    headers: { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body)
  });
}

function formatSize(bytes) {
  if (!bytes) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${value.toFixed(value >= 10 || unit === 0 ? 0 : 1)} ${units[unit]}`;
}

/* ===== Modals ===== */

/* Themes read body[data-modal] to react to a dialog being up, which beats
   every theme writing its own :has(.overlay.open) and breaking when a class
   gets renamed. Kept in one place so it cannot drift from reality. */
function syncModalState() {
  document.body.dataset.modal = document.querySelector(".overlay.open")
    ? "open"
    : "closed";
}

function openModal(id) {
  const overlay = document.getElementById(id);
  if (overlay) overlay.classList.add("open");
  syncModalState();
}

function closeModal(id) {
  const overlay = document.getElementById(id);
  if (overlay) overlay.classList.remove("open");
  syncModalState();
}

document.addEventListener("click", (event) => {
  const overlay = event.target.closest("[data-close-on-backdrop]");
  if (overlay && event.target === overlay) {
    overlay.classList.remove("open");
    overlay.dispatchEvent(new CustomEvent("modal-closed"));
    syncModalState();
    return;
  }

  const closeBtn = event.target.closest("[data-close-modal]");
  if (closeBtn) {
    const parent = closeBtn.closest(".overlay");
    if (parent) {
      parent.classList.remove("open");
      parent.dispatchEvent(new CustomEvent("modal-closed"));
      syncModalState();
    }
  }
});

document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape") return;
  document.querySelectorAll(".overlay.open").forEach((overlay) => {
    overlay.classList.remove("open");
    overlay.dispatchEvent(new CustomEvent("modal-closed"));
  });
  syncModalState();
});

/* ===== Mobile navigation ===== */
document.addEventListener("DOMContentLoaded", () => {
  const toggle = document.getElementById("navToggle");
  const nav = document.getElementById("mainNav");
  if (!toggle || !nav) return;
  toggle.addEventListener("click", () => {
    const open = nav.classList.toggle("open");
    toggle.setAttribute("aria-expanded", String(open));
  });
});

/* ===== Update Checker ===== */
async function checkUpdate() {
  const badge = document.getElementById("appVersionBadge");
  if (!badge) return;

  const current = badge.dataset.currentVersion;
  if (!current) return;

  const cacheKey = "aniworld_latest_release";
  const cacheTimeKey = "aniworld_latest_release_time";

  const now = Date.now();
  let latest = localStorage.getItem(cacheKey);
  const lastCheck = localStorage.getItem(cacheTimeKey);

  if (!latest || !lastCheck || now - parseInt(lastCheck) > 24 * 60 * 60 * 1000) {
    try {
      const res = await fetch("https://api.github.com/repos/phoenixthrush/AniWorld-Downloader/releases/latest");
      if (res.ok) {
        const data = await res.json();
        latest = data.tag_name.replace(/^v\.?/, "");
        localStorage.setItem(cacheKey, latest);
      }
    } catch (e) {
      console.error("Failed to check for updates", e);
    } finally {
      // Always update the check time so we don't spam the API on failures or rate limits
      localStorage.setItem(cacheTimeKey, now.toString());
    }
  }

  if (latest && isNewerVersion(latest, current)) {
    badge.innerHTML = `v${current} <span class="update-available-badge">Update Available</span>`;
  }
}

function isNewerVersion(latest, current) {
  const l = latest.split('.').map(Number);
  const c = current.split('.').map(Number);
  for (let i = 0; i < Math.max(l.length, c.length); i++) {
    const lPart = l[i] || 0;
    const cPart = c[i] || 0;
    if (lPart > cPart) return true;
    if (lPart < cPart) return false;
  }
  return false;
}

document.addEventListener("DOMContentLoaded", checkUpdate);

/* ===== Tabs over a page's sections =====
 * The missing, recommendations and quality pages render one
 * <section data-section="anime|series|movies"> per area. pageTabs() turns
 * them into a tab bar in `host` and shows only the chosen one, remembered per
 * page. Call update(list) after every render.
 */
const TAB_SITE_COLOURS = { anime: "aniworld", series: "sto", movies: "megakino" };

function pageTabs(host, page) {
  const storeKey = `aw-tab-${page}`;
  let active = localStorage.getItem(storeKey) || "";
  let root = null;
  let built = "";

  function moveThumb(instant) {
    const thumb = host.querySelector(".segmented-thumb");
    const button = host.querySelector(".segmented-btn.active");
    if (!thumb || !button) return;
    if (instant) thumb.style.transition = "none";
    thumb.style.width = `${button.offsetWidth}px`;
    thumb.style.transform = `translateX(${button.offsetLeft}px)`;
    if (instant) {
      void thumb.offsetWidth; // apply the position before the transition comes back
      thumb.style.transition = "";
    }
  }

  function show(instant) {
    document.body.dataset.site = TAB_SITE_COLOURS[active] || "aniworld";
    host.querySelectorAll("[data-tab]").forEach((button) => {
      button.classList.toggle("active", button.dataset.tab === active);
    });
    root.querySelectorAll("section[data-section]").forEach((section) => {
      section.hidden = section.dataset.section !== active;
    });
    moveThumb(instant);
  }

  function update(list) {
    root = list;
    const sections = [...list.querySelectorAll("section[data-section]")];
    host.hidden = !sections.length;
    if (!sections.length) return;
    if (!sections.some((section) => section.dataset.section === active)) {
      active = sections[0].dataset.section;
    }
    const html =
      `<div class="segmented-track"><div class="segmented-thumb"></div>` +
      sections
        .map((section) => {
          const title = section.querySelector(".missing-section-title");
          const label = title ? title.firstChild.textContent.trim() : section.dataset.section;
          const count = section.dataset.count || "";
          return (
            `<button class="segmented-btn" data-tab="${esc(section.dataset.section)}">` +
            `${esc(label)}${count ? ` <span class="tab-count">${esc(count)}</span>` : ""}</button>`
          );
        })
        .join("") +
      `</div>`;
    // A reload during a scan renders the same tabs again: keep the bar, or
    // its thumb would slide in from the first tab every time
    const rebuilt = html !== built;
    if (rebuilt) {
      host.innerHTML = html;
      built = html;
    }
    show(rebuilt);
  }

  host.addEventListener("click", (event) => {
    const button = event.target.closest("[data-tab]");
    if (!button || !root) return;
    active = button.dataset.tab;
    localStorage.setItem(storeKey, active);
    show();
  });
  window.addEventListener("resize", moveThumb);
  if (document.fonts) document.fonts.ready.then(moveThumb);
  return { update };
}

/* ===== German or every language =====
 * The missing and recommendations pages hide series that are not out in
 * German by default. The choice is shared between the pages.
 */
const GERMAN_LANGUAGES = ["German Sub", "German Dub"];
const LANGUAGE_FILTER_KEY = "aw-language-filter";

function germanOnly() {
  return localStorage.getItem(LANGUAGE_FILTER_KEY) !== "all";
}

function setGermanOnly(on) {
  localStorage.setItem(LANGUAGE_FILTER_KEY, on ? "german" : "all");
}

// The language to preselect: the given one while it is allowed, otherwise
// German Sub before German Dub among the offered ones
function pickLanguage(offered, current) {
  const allowed = germanOnly() ? offered.filter((label) => GERMAN_LANGUAGES.includes(label)) : offered;
  if (allowed.includes(current)) return current;
  return GERMAN_LANGUAGES.find((label) => allowed.includes(label)) || allowed[0] || "";
}

function allowedLanguages(offered) {
  return germanOnly() ? offered.filter((label) => GERMAN_LANGUAGES.includes(label)) : offered;
}

// A switch "German only / all languages" in `host`; onChange re-renders
function languageSwitch(host, onChange) {
  host.innerHTML =
    `<label class="checkbox language-switch">` +
    `<input type="checkbox" ${germanOnly() ? "checked" : ""} />` +
    `<span>${esc(t("lang.german_only", "German only (Sub or Dub)"))}</span></label>`;
  host.querySelector("input").addEventListener("change", (event) => {
    setGermanOnly(event.target.checked);
    onChange();
  });
}
