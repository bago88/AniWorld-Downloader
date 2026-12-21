"""How much of a running download has arrived and how big it will end up.

Opt-in with ANIWORLD_SHOW_DOWNLOAD_SIZE=1. Most streams do not announce their
size, so the total is projected from the share that has arrived so far.
"""

import os

KIB = 1024
MIB = KIB * 1024
GIB = MIB * 1024

SIZE_FIELDS = ("downloaded_bytes", "total_bytes", "total_estimated")

# Below this share a projection swings too wildly to be worth showing.
MIN_ESTIMATE_FRACTION = 0.02
# Percentages at which the projection is remembered for the size log line.
LOGGED_MARKS = (10, 50, 90)


def download_size_enabled():
    return os.getenv("ANIWORLD_SHOW_DOWNLOAD_SIZE", "0") == "1"


def estimate_total(downloaded, fraction):
    """Projected total bytes, or 0 while too little has arrived to tell."""
    if downloaded <= 0 or fraction < MIN_ESTIMATE_FRACTION:
        return 0
    return round(downloaded / min(fraction, 1.0))


def format_size(size):
    if size >= GIB:
        return f"{size / GIB:.1f} GB"
    if size >= MIB:
        return f"{size / MIB:.0f} MB"
    if size >= KIB:
        return f"{size / KIB:.0f} KB"
    return f"{int(size)} B"


def size_label(progress):
    """'312 MB / ~1.2 GB', or just '312 MB' while the total is unknown.

    Episodes loading side by side get one label each, joined by ' + '.
    """
    parts = progress.get("size_parts")
    if parts:
        return " + ".join(label for label in map(size_label, parts) if label)
    downloaded = progress.get("downloaded_bytes") or 0
    if downloaded <= 0:
        return ""
    label = format_size(downloaded)
    total = progress.get("total_bytes") or 0
    if total > 0:
        approx = "~" if progress.get("total_estimated") else ""
        label += f" / {approx}{format_size(total)}"
    return label


def record_marks(marks, percent, total):
    """Keep the first projection made at or past each logged percentage."""
    if total <= 0:
        return
    for mark in LOGGED_MARKS:
        if percent >= mark and mark not in marks:
            marks[mark] = total


def size_log_line(file_name, final_bytes, marks, provider, mode):
    """'... final 487.5 MB, estimate 10%: 725.2 MB, 50%: - MB, 90%: ...'.

    Every mark carries its own unit so a log parser can read each one alone.
    """
    estimates = ", ".join(
        f"{mark}%: {marks[mark] / MIB:.1f} MB" if mark in marks else f"{mark}%: - MB"
        for mark in LOGGED_MARKS
    )
    return (
        f"Download size: {file_name} final {final_bytes / MIB:.1f} MB, "
        f"estimate {estimates} ({provider}, {mode})"
    )
