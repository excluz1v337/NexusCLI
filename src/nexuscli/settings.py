"""User-owned local paths; never load project config automatically."""

import os
from dataclasses import dataclass
from pathlib import Path

from platformdirs import user_data_path


@dataclass(frozen=True)
class LocalPaths:
    home: Path
    db: Path
    config: Path

    @classmethod
    def from_env(
        cls, db: Path | None = None, config: Path | None = None
    ) -> "LocalPaths":
        home = Path(os.environ.get("NEXUS_HOME") or user_data_path("nexuscli", appauthor=False))
        home = home.expanduser().absolute()
        return cls(
            home=home,
            db=(db or home / "index.sqlite3").expanduser().absolute(),
            config=(config or home / "nexuscli.toml").expanduser().absolute(),
        )

    def prepare_db(self) -> None:
        self.db.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
