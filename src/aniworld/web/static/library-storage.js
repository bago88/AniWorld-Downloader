/* Library storage card: one ring per disk the downloads land on. */

(function () {
  const container = document.getElementById("storageDisks");
  const unavailableHint = document.getElementById("storageUnavailable");
  const refreshBtn = document.getElementById("libraryRefresh");
  if (!container) return;

  function locationLabel(location) {
    return location.custom_path_id ? location.label : t("index.default", "Default");
  }

  function usedPercent(disk) {
    const measured = disk.used + disk.free;
    return measured ? Math.round((disk.used / measured) * 100) : 0;
  }

  function renderDisk(disk) {
    const percent = usedPercent(disk);
    const names = disk.locations.map(locationLabel).join(" · ");
    const paths = disk.locations.map((location) => location.path).join("\n");
    const used = formatSize(disk.used);
    const free = formatSize(disk.free);
    const ringLabel = t("library.storage_ring", "{percent}% used", { percent });

    return `
      <div class="storage-disk${disk.low ? " is-low" : ""}">
        <div class="storage-ring" style="--used: ${percent}" role="img" aria-label="${esc(ringLabel)}">
          <span>${percent}%</span>
        </div>
        <div class="storage-legend">
          <div class="storage-names" title="${esc(paths)}">${esc(names)}</div>
          <div class="storage-row"><span class="storage-dot used"></span>${esc(t("library.storage_used", "Used: {size}", { size: used }))}</div>
          <div class="storage-row"><span class="storage-dot free"></span>${esc(t("library.storage_free", "Free: {size}", { size: free }))}</div>
          ${disk.low ? `<div class="storage-warning">${esc(t("library.storage_low", "Running low on space"))}</div>` : ""}
        </div>
      </div>`;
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

  async function load() {
    let data;
    try {
      data = await apiFetch("/api/storage");
    } catch (error) {
      container.innerHTML = `<div class="empty-state">${esc(t("library.storage_failed", "Could not read the disk space."))}</div>`;
      return;
    }
    container.innerHTML = (data.disks || []).map(renderDisk).join("");
    renderUnavailable(data.unavailable || []);
  }

  if (refreshBtn) refreshBtn.addEventListener("click", load);
  load();
})();
