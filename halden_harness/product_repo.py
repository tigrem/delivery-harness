from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path


class ProductRepositoryError(RuntimeError):
    pass


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(name or "")) or "product"


class ProductRepository:
    """One local git repository per product.

    The remote is explicit configuration and is never pushed by this module.
    """

    def __init__(self, root: Path, product_id: str, *, remote: str = ""):
        self.root = Path(root)
        self.product_id = str(product_id)
        self.path = self.root / _safe(self.product_id)
        self.remote = remote or ""

    @property
    def url(self) -> str:
        return self.remote or self.path.resolve().as_uri()

    def _git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *args], cwd=str(self.path), text=True,
                              capture_output=True, check=check)

    def ensure(self) -> Path:
        self.path.mkdir(parents=True, exist_ok=True)
        if not (self.path / ".git").exists():
            subprocess.run(["git", "init", "-q"], cwd=str(self.path), check=True,
                           capture_output=True, text=True)
            self._git("symbolic-ref", "HEAD", "refs/heads/main", check=False)
        return self.path

    def head(self) -> str:
        return self._git("rev-parse", "HEAD").stdout.strip()

    def commit_count(self) -> int:
        return int(self._git("rev-list", "--count", "HEAD").stdout.strip() or 0)

    def write_files(self, files: dict[str, str]) -> None:
        for name, content in files.items():
            target = self.path / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")

    def run_checks(self, timeout: float = 60.0) -> tuple[bool, str]:
        proc = subprocess.run([sys.executable, "checks.py"], cwd=str(self.path),
                              text=True, capture_output=True, timeout=timeout)
        return proc.returncode == 0, (proc.stdout + proc.stderr)[-2000:]

    def _status(self) -> str:
        return self._git("status", "--porcelain", "--untracked-files=all").stdout.strip()

    def stage_product_files(self) -> None:
        """Stage only the intended product files, never the whole tree."""
        names = [n for n in ("README.md", "desk.py", "checks.py", "policy.json", ".gitignore")
                 if (self.path / n).exists()]
        if (self.path / "issues").exists():
            names.append("issues")
        if not names:
            raise ProductRepositoryError("no product files to stage")
        self._git("add", "--", *names)

    def record_version(self, *, order_id: str, version: str, title: str) -> str:
        """Commit one issue + product version; returns the product commit (idempotent)."""
        key = f"order:{order_id} version:{version}"
        found = self._git("log", "--format=%H", "--fixed-strings", f"--grep=[{key}]",
                          check=False).stdout.strip().splitlines()
        if found:
            dirty = self._status()
            if dirty:
                raise ProductRepositoryError(
                    f"product content for {key} differs from commit {found[0]}: "
                    f"{dirty[:300]}")
            return found[0]
        issue = self.path / "issues" / f"{_safe(order_id)}-v{_safe(version)}.md"
        issue.parent.mkdir(parents=True, exist_ok=True)
        issue.write_text(f"# {title}\n\nOrder: {order_id}\nVersion: {version}\n",
                         encoding="utf-8")
        self.stage_product_files()
        self._git("-c", "user.name=Delivery Harness", "-c", "user.email=harness@localhost",
                  "commit", "-q", "-m", f"Release {version}: {title} [{key}]")
        return self.head()
