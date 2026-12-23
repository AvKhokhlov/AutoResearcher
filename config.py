import os
import re
from dataclasses import dataclass
from pathlib import Path

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


@dataclass(frozen=True)
class Settings:
    home: Path
    project: str
    neo4j_uri: str
    neo4j_user: str
    neo4j_password: str

    @property
    def root(self) -> Path:
        return self.home / "projects" / self.project

    @property
    def store_dir(self) -> Path:
        return self.root / "store"

    @property
    def memory_dir(self) -> Path:
        return self.root / "memory"

    @property
    def profiles_dir(self) -> Path:
        return self.root / "profiles"

    @property
    def reports_dir(self) -> Path:
        return self.root / "reports"

    @property
    def extensions_dir(self) -> Path:
        return self.root / "extensions"

    @property
    def runs_dir(self) -> Path:
        return self.root / "runs"

    def ensure_dirs(self) -> None:
        for path in (
            self.root,
            self.store_dir,
            self.memory_dir,
            self.profiles_dir / "models",
            self.profiles_dir / "experiments",
            self.reports_dir,
            self.extensions_dir,
            self.runs_dir,
            self.home / "neo4j",
        ):
            path.mkdir(parents=True, exist_ok=True)
        state = self.memory_dir / "RESEARCH_STATE.md"
        if not state.exists():
            state.write_text("# Current research state\n\n", encoding="utf-8")


def load_settings() -> Settings:
    home = Path(os.environ.get("AUTORESEARCH_HOME", "~/.autoresearch")).expanduser().resolve()
    project = os.environ.get("AUTORESEARCH_PROJECT", "default")
    if not _ID_RE.match(project):
        raise ValueError(f"Invalid AUTORESEARCH_PROJECT: {project!r}")
    return Settings(
        home=home,
        project=project,
        neo4j_uri=os.environ.get("NEO4J_URI", "bolt://localhost:7687"),
        neo4j_user=os.environ.get("NEO4J_USER", "neo4j"),
        neo4j_password=os.environ.get("NEO4J_PASSWORD", "autoresearch"),
    )
