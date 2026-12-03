/* Library storage card: a one-line summary that opens into one ring per disk,
   each ring split into the download locations on that disk. */

(function () {
  const card = document.getElementById("libraryStorage");
  const container = document.getElementById("storageDisks");
  const barFill = document.getElementById("storageBarFill");
  const compactText = document.getElementById("storageCompactText");
  const compactWarning = document.getElementById("storageCompactWarning");
  const unavailableHint = document.getElementById("storageUnavailable");
  const waitingHint = document.getElementById("storageWaiting");
  const refreshBtn = document.getElementById("libraryRefresh");
  const measureBtn = document.getElementById("storageRefresh");
  const measuredHint = document.getElementById("storageMeasured");
  if (!card) return;

  const OPEN_KEY = "libraryStorageOpen";
  const LOCATION_COLOURS = 5;
  const POLL_MS = 5000;
  const WAITING_POLL_MS = 30000;
  const MAX_POLLS = 24;
  let polls = 0;
  let pollTimer = null;
  let lastDisks = [];

  function rememberOpen() {
    try {
      localStorage.setItem(OPEN_KEY, card.open ? "1" : "0");
    } catch (error) {
      /* private mode or blocked storage, the card just starts closed */
    }
  }

  function restoreOpen() {
    try {
      card.open = localStorage.getItem(OPEN_KEY) === "1";
    } catch (error) {
      card.open = false;
    }
  }

  function locationLabel(location) {
    return location.custom_path_id ? location.label : t("index.default", "Default");
  }

  // Like formatSize, but with one decimal up to 100 so 19.2 TB is not shown as 19 TB
  function sizeLabel(bytes) {
    const units = ["B", "KB", "MB", "GB", "TB", "PB"];
    let value = bytes || 0;
    let unit = 0;
    while (value >= 1024 && unit < units.length - 1) {
      value /= 1024;
      unit += 1;
    }
    const digits = unit === 0 || value >= 100 ? 0 : 1;
    return `${Number(value.toFixed(digits))}\u00a0${units[unit]}`;
  }

  function percentText(ratio) {
    const percent = ratio * 100;
    const rounded = percent > 0 && percent < 10 ? percent.toFixed(1) : Math.round(percent);
    return t("library.storage_percent", "{percent}%", { percent: rounded });
  }

  function sizeText(bytes, ratio) {
    return `${sizeLabel(bytes)} · ${percentText(ratio)}`;
  }

  function legendRow(colour, label, value, title) {
    return `
      <li class="storage-row"${title ? ` title="${esc(title)}"` : ""}>
        <span class="storage-dot" style="background: ${colour}"></span>
        <span class="storage-label">${esc(label)}</span>
        <span class="storage-value">${esc(value)}</span>
      </li>`;
  }

  // Locations with the same folder are drawn once, so the ring never overflows
  function segmentsOf(disk, colours) {
    const drawn = new Set();
    const segments = [];
    disk.locations.forEach((location, index) => {
      if (location.size == null || drawn.has(location.path)) return;
      drawn.add(location.path);
      segments.push({ colour: colours[index], bytes: location.size });
    });
    const known = segments.reduce((sum, segment) => sum + segment.bytes, 0);
    const other = disk.other ?? Math.max(0, disk.used - known);
    segments.push({ colour: "var(--storage-other)", bytes: other });
    return segments;
  }

  function ringFill(disk, colours, measured) {
    let at = 0;
    const stops = segmentsOf(disk, colours).map((segment) => {
      const start = at;
      at = Math.min(100, at + (segment.bytes / measured) * 100);
      return `${segment.colour} ${start}% ${at}%`;
    });
    stops.push(`var(--storage-free) ${at}% 100%`);
    return `conic-gradient(${stops.join(", ")})`;
  }

  function renderDisk(disk) {
    const measured = disk.used + disk.free || 1;
    const total = disk.total || 1;
    const usedRatio = disk.used / measured;
    const percent = Math.round(usedRatio * 100);
    const colours = disk.locations.map((_, index) => `var(--storage-c${index % LOCATION_COLOURS})`);
    const pending = t("library.storage_pending", "calculating…");
    const ringLabel = t("library.storage_ring", "{percent}% used", { percent });
    const summary = t(
      "library.storage_summary",
      "Total {total} · used {used} ({percent}) · free {free}",
      {
        total: sizeLabel(disk.total),
        used: sizeLabel(disk.used),
        percent: percentText(usedRatio),
        free: sizeLabel(disk.free)
      }
    );

    // Empty locations (0 B, e.g. an unused default folder) only add noise to the legend
    const rows = disk.locations.flatMap((location, index) => {
      if (location.size === 0) return [];
      const value =
        location.size == null ? pending : sizeText(location.size, location.share || 0);
      return [legendRow(colours[index], locationLabel(location), value, location.path)];
    });
    const other = disk.other == null ? pending : sizeText(disk.other, disk.other / total);
    rows.push(legendRow("var(--storage-other)", t("library.storage_other", "Other"), other));
    rows.push(
      legendRow(
        "var(--storage-free)",
        t("library.storage_free_label", "Free"),
        sizeText(disk.free, disk.free / total)
      )
    );

    return `
      <div class="storage-disk${disk.low ? " is-low" : ""}">
        <div class="storage-summary">${esc(summary)}</div>
        <div class="storage-body">
          <div class="storage-ring" style="--ring-fill: ${ringFill(disk, colours, measured)}" role="img" aria-label="${esc(ringLabel)}">
            <span>${percent}%</span>
          </div>
          <ul class="storage-legend">${rows.join("")}</ul>
        </div>
        ${disk.low ? `<div class="storage-warning">${esc(t("library.storage_low", "Running low on space"))}</div>` : ""}
      </div>`;
  }

  function renderCompact(disks) {
    const used = disks.reduce((sum, disk) => sum + disk.used, 0);
    const free = disks.reduce((sum, disk) => sum + disk.free, 0);
    const total = disks.reduce((sum, disk) => sum + disk.total, 0);
    const low = disks.some((disk) => disk.low);

    barFill.style.width = `${used + free ? Math.round((used / (used + free)) * 100) : 0}%`;
    compactText.textContent = t("library.storage_compact", "{used} of {total} used · {free} free", {
      used: sizeLabel(used),
      total: sizeLabel(total),
      free: sizeLabel(free)
    });
    compactWarning.textContent = t("library.storage_low", "Running low on space");
    compactWarning.hidden = !low;
    card.classList.toggle("is-low", low);
  }

  // Sizes next to the matching locations in the library tree below
  function annotateTree() {
    const byPath = new Map();
    lastDisks.forEach((disk) =>
      disk.locations.forEach((location) => byPath.set(location.path, location))
    );
    document.querySelectorAll("[data-storage-path]").forEach((node) => {
      const location = byPath.get(node.dataset.storagePath);
      if (!location || !location.exists || location.size === 0) {
        node.textContent = "";
      } else if (location.size == null) {
        node.textContent = t("library.storage_pending", "calculating…");
      } else {
        node.textContent = sizeText(location.size, location.share || 0);
      }
    });
  }

  function renderUnavailable(locations) {
    if (!locations.length) {
      unavailableHint.hidden = true;
      return;
    }
    const names = locations
      .map((location) => `${locationLabel(location)} (${location.path})`)
      .join(", ");
    unavailableHint.textContent = t("library.storage_unavailable", "Not readable: {names}", {
      names
    });
    unavailableHint.hidden = false;
  }

  function stillMeasuring(disks) {
    return disks.some((disk) => disk.locations.some((location) => location.size_pending));
  }

  // "Stand: 21:47", with the date once it is not from today
  function measuredText(unixSeconds) {
    const when = new Date(unixSeconds * 1000);
    const sameDay = when.toDateString() === new Date().toDateString();
    const time = sameDay
      ? when.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })
      : when.toLocaleString([], {
          day: "2-digit",
          month: "2-digit",
          hour: "2-digit",
          minute: "2-digit"
        });
    return t("library.storage_measured", "As of {time}", { time });
  }

  function paintMeasuring(data) {
    if (!measureBtn) return;
    const measuring = stillMeasuring(lastDisks) && !data.sizes_waiting_for_downloads;
    measureBtn.disabled = measuring;
    measureBtn.querySelector("i").classList.toggle("fa-spin", measuring);
    measureBtn.querySelector("[data-storage-refresh-label]").textContent = measuring
      ? t("library.storage_measuring", "measuring…")
      : t("library.storage_refresh", "Measure again");
    measuredHint.hidden = !data.measured_at;
    if (data.measured_at) measuredHint.textContent = measuredText(data.measured_at);
  }

  // `fromButton` says a refused refresh was asked for by hand and needs an answer
  async function load(refresh = false, fromButton = false) {
    clearTimeout(pollTimer);
    let data;
    try {
      data = await apiFetch(refresh ? "/api/storage?refresh=1" : "/api/storage");
    } catch (error) {
      compactText.textContent = t("library.storage_failed", "Could not read the disk space.");
      return;
    }
    if (fromButton && data.refresh_accepted === false) {
      showToast(
        t("library.storage_too_soon", "Measured just now, possible again in {n} s.", {
          n: data.refresh_retry_seconds
        })
      );
    }
    lastDisks = data.disks || [];
    renderCompact(lastDisks);
    container.innerHTML = lastDisks.map(renderDisk).join("");
    renderUnavailable(data.unavailable || []);
    annotateTree();
    waitingHint.hidden = !data.sizes_waiting_for_downloads;
    paintMeasuring(data);

    // Downloads can run for hours, so wait for them slowly and without a limit
    if (data.sizes_waiting_for_downloads) {
      polls = 0;
      pollTimer = setTimeout(load, WAITING_POLL_MS);
    } else if (stillMeasuring(lastDisks)) {
      // a long walk is followed slowly, so the button does not stay stuck on "measuring"
      polls += 1;
      pollTimer = setTimeout(load, polls <= MAX_POLLS ? POLL_MS : WAITING_POLL_MS);
    }
  }

  restoreOpen();
  card.addEventListener("toggle", rememberOpen);
  document.addEventListener("library:locations", annotateTree);
  if (refreshBtn) {
    refreshBtn.addEventListener("click", () => {
      polls = 0;
      load(true);
    });
  }
  if (measureBtn) {
    measureBtn.addEventListener("click", () => {
      polls = 0;
      load(true, true);
    });
  }
  load();
})();
