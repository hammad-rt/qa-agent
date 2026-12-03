"""Evidence file naming, attempt-aware, and never overwriting an earlier file.

  attempt 1 : <case>-<nn>-<what>.png          (unchanged, so old runs and reports keep working)
  attempt k : <case>-a<k>-<nn>-<what>.png     (k >= 2: a redo / rerun of the same case)
  login     : login-<app>-<account>-<n>.png   (n = 1, 2, ... one per login attempt)
  helpers   : <prefix><name>.png, or <name>-<n>.png when that name is already taken
Each png has a masked page-text snapshot .txt with the same base name. <nn> continues after the highest number
already on disk for that case and attempt, so a new process (resume, rerun) or a new Evidence never reuses a name.
The attempt of a case is state.data["case_attempts"][case_id] (default 1); the case queue sets it."""
from __future__ import annotations

import re
from pathlib import Path

from ..redact import redact


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:40] or "shot"


def free_name(prefix: str, stem: str, ext: str = ".png", always_number: bool = False) -> str:
    """prefix+stem+ext, or prefix+stem-<n>+ext with the first unused n. With always_number the first name is
    already -1, so every attempt of the same thing is numbered."""
    first = f"{prefix}{stem}-1{ext}" if always_number else f"{prefix}{stem}{ext}"
    if not Path(first).exists():
        return first
    n = 2
    while Path(f"{prefix}{stem}-{n}{ext}").exists():
        n += 1
    return f"{prefix}{stem}-{n}{ext}"


class Evidence:
    def __init__(self, run_dir: Path):
        self.shots = run_dir / "shots"
        self.snaps = run_dir / "snapshots"
        self.shots.mkdir(parents=True, exist_ok=True)
        self.snaps.mkdir(parents=True, exist_ok=True)
        self._n: dict[str, int] = {}

    def _on_disk(self, stem: str) -> int:
        """Highest <nn> already used under this case/attempt stem, in shots/ and snapshots/."""
        pat = re.compile(re.escape(stem) + r"-(\d+)-")
        best = 0
        for d in (self.shots, self.snaps):
            for p in d.glob(stem + "-*"):
                m = pat.match(p.name)
                if m:
                    best = max(best, int(m.group(1)))
        return best

    def next_name(self, case_id: str, what: str, attempt: int = 1) -> str:
        stem = slug(case_id) + (f"-a{attempt}" if attempt and attempt > 1 else "")
        n = max(self._n.get(stem, 0), self._on_disk(stem)) + 1
        self._n[stem] = n
        return f"{stem}-{n:02d}-{slug(what)}"

    def paths(self, case_id: str, what: str, attempt: int = 1) -> tuple[Path, Path]:
        base = self.next_name(case_id, what, attempt)
        return self.shots / f"{base}.png", self.snaps / f"{base}.txt"

    def save_snapshot(self, path: Path, page_text: str, keep_emails: tuple[str, ...] = ()) -> Path:
        path.write_text(redact(page_text, keep_emails=keep_emails))
        return path
