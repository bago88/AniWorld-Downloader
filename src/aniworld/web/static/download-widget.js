/* The floating card with the running download, on every page but the queue.
 *
 * It has no poller of its own. queue-badge.js asks it which URL to poll and
 * how soon, then hands every answer to update().
 */

(function () {
  const card = document.getElementById("downloadWidget");
  if (!card) return;

  const ACTIVE_DELAY = 2000;
  const STORAGE_KEY = "downloadWidget";
  // One running row is all the card shows; "total" counts the rest
  const POLL_URL = "/api/queue?status=running&limit=1";

  const fill = card.querySelector("[data-widget-fill]");
  const titleNode = card.querySelector("[data-widget-title]");
  const metaNode = card.querySelector("[data-widget-meta]");
  const speedNode = card.querySelector("[data-widget-speed]");
  const percentNodes = card.querySelectorAll("[data-widget-percent]");
  const collapseBtn = card.querySelector("[data-widget-collapse]");
  const hideBtn = card.querySelector("[data-widget-hide]");
  // only there with the download controls setting on
  const pauseBtn = card.querySelector("[data-widget-pause]");

  let running = false;
  let paused = false;

  card.style.setProperty("--progress-step", `${ACTIVE_DELAY + 200}ms`);

  function readState() {
    try {
      return sessionStorage.getItem(STORAGE_KEY) || "";
    } catch (error) {
      return "";
    }
  }

  function saveState(value) {
    try {
      sessionStorage.setItem(STORAGE_KEY, value);
    } catch (error) {
      // private mode: the choice just lasts until the next page load
    }
  }

  let state = readState();

  function isDismissed() {
    return state === "hidden";
  }

  function applyCollapsed() {
    const collapsed = state === "collapsed";
    card.classList.toggle("is-collapsed", collapsed);
    collapseBtn.setAttribute("aria-expanded", String(!collapsed));
    // i18n.js translates titles once more on load, so it has to see the new key
    collapseBtn.dataset.i18nTitle = collapsed ? "widget.expand" : "widget.collapse";
    collapseBtn.title = t(collapseBtn.dataset.i18nTitle, collapsed ? "Expand" : "Collapse");
  }

  // Same sum as the queue page: finished episodes plus the share of the one
  // ffmpeg is writing right now, over the episodes in the item.
  function itemPercent(item, ffmpeg) {
    const count = item.total_episodes || 1;
    const done = item.current_episode || 0;
    const partial = ffmpeg.active ? (ffmpeg.percent || 0) / 100 : 0;
    return Math.min(100, Math.round(((done + partial) / count) * 100));
  }

  function metaLine(item, others) {
    const parts = [];
    if (item.total_episodes > 1) {
      parts.push(
        t("queue.episode_of", "Episode {current} of {total}", {
          current: Math.min((item.current_episode || 0) + 1, item.total_episodes),
          total: item.total_episodes
        })
      );
    }
    if (others > 0) parts.push(t("widget.more", "+{n} more", { n: others }));
    // only sent with the time estimate setting on
    if (item.eta_seconds != null) {
      parts.push(t("eta.left", "{time} left", { time: etaLabel(item.eta_seconds) }));
    }
    return parts.join(" · ");
  }

  /* The card itself links to the queue. The title link is built through the
     DOM because the parser would not keep an <a> nested in another, and the
     innermost link is the one a click follows. It is only rebuilt when it
     changes, so a poll does not swap it out from under the pointer. */
  function showTitle(item) {
    const title = item.title || "";
    const link = seriesPageLink(item.series_url);
    const current = titleNode.querySelector("a");
    if (!link) {
      if (current || titleNode.textContent !== title) titleNode.textContent = title;
      return;
    }
    if (current && current.getAttribute("href") === link && current.textContent === title) return;
    const anchor = document.createElement("a");
    anchor.className = "series-link";
    anchor.href = link;
    anchor.title = t("queue.open_series", "Open series");
    anchor.textContent = title;
    titleNode.replaceChildren(anchor);
  }

  function show(item, total, ffmpeg) {
    const percent = itemPercent(item, ffmpeg);
    showTitle(item);
    metaNode.textContent = metaLine(item, total - 1);
    metaNode.hidden = !metaNode.textContent;
    fill.style.width = `${percent}%`;
    percentNodes.forEach((node) => {
      node.textContent = `${percent}%`;
    });
    const joining = ffmpeg.active && ffmpeg.phase === "joining";
    let speed = (ffmpeg.active && ffmpeg.bandwidth) || "0 MB/s";
    if (joining) speed = t("queue.joining", "Joining…");
    else if (paused) speed = t("pause.paused", "Paused");
    speedNode.textContent = ffmpeg.active && ffmpeg.size ? `${ffmpeg.size} · ${speed}` : speed;
    card.hidden = false;
  }

  function paintPause(controls) {
    if (!pauseBtn || !controls) return;
    paused = Boolean(controls.paused);
    pauseBtn.dataset.i18nTitle = paused ? "pause.resume" : "pause.pause";
    pauseBtn.title = t(pauseBtn.dataset.i18nTitle, paused ? "Resume" : "Pause");
    pauseBtn.querySelector("i").className = `fa-solid ${paused ? "fa-play" : "fa-pause"}`;
  }

  function update(data) {
    paintPause(data.download_controls);
    const items = data.items || [];
    running = items.length > 0;
    if (!running || isDismissed()) {
      card.hidden = true;
      return;
    }
    const item = items[0];
    show(item, data.total || items.length, itemProgress(item, data));
  }

  // With parallel downloads several items run at once; the per-item numbers
  // keep another item's episodes out of this card
  function itemProgress(item, data) {
    const byItem = data.ffmpeg_progress_by_item || {};
    if (byItem[item.id]) return byItem[item.id];
    // the overall numbers only when they cannot belong to another item
    return Object.keys(byItem).length ? {} : data.ffmpeg_progress || {};
  }

  collapseBtn.addEventListener("click", () => {
    state = state === "collapsed" ? "" : "collapsed";
    saveState(state);
    applyCollapsed();
  });

  if (pauseBtn) {
    pauseBtn.addEventListener("click", async () => {
      try {
        paintPause(await apiSend(`/api/downloads/${paused ? "resume" : "pause"}`, "POST", {}));
      } catch (error) {
        showToast(error.message);
      }
    });
  }

  hideBtn.addEventListener("click", () => {
    state = "hidden";
    saveState(state);
    card.hidden = true;
    running = false;
  });

  applyCollapsed();

  window.downloadWidget = {
    // null hands the poller back to the plain counts and its usual pace
    pollUrl: () => (isDismissed() ? null : POLL_URL),
    pollDelay: () => (running && !isDismissed() ? ACTIVE_DELAY : null),
    update
  };
})();
