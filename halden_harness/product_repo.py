from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path


class ProductRepositoryError(RuntimeError):
    pass


class ProductContentConflict(ProductRepositoryError):
    """An existing order/version commit has different generated content."""


def next_patch_version(version: str) -> str:
    m = re.match(r"^(\d+)\.(\d+)\.(\d+)$", version or "")
    if not m:
        raise ProductRepositoryError(f"cannot advance malformed version {version!r}")
    return f"{m.group(1)}.{m.group(2)}.{int(m.group(3)) + 1}"


def safe_product_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(name or "")) or "product"


_safe = safe_product_name


def canonical_product_slug(store, product_id: str) -> str:
    """The one canonical identity recorded for a product, or a fail-closed error."""
    rows = store.query_all(
        "SELECT DISTINCT client_name FROM orders "
        "WHERE product_id=? AND client_name IS NOT NULL AND client_name<>''",
        (product_id,),
    )
    names = sorted({str(r["client_name"]).strip() for r in rows
                    if str(r["client_name"]).strip()})
    if len(names) != 1:
        raise ProductRepositoryError(
            f"cannot resolve a stable product identity for {product_id!r} "
            f"(client names: {names or 'none'})")
    return safe_product_name(names[0])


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

    def local_remote_path(self) -> Path | None:
        """The remote as a local path when it is one, else None (hosted remote)."""
        value = (self.remote or "").strip()
        if not value:
            return None
        if value.startswith("file://"):
            value = value[len("file://"):]
        if re.match(r"^[A-Za-z]:[\\/]", value) or value.startswith(("/", "\\", ".", "~")):
            return Path(value).expanduser()
        return None

    def ensure_remote(self) -> None:
        """Create a missing local bare remote; a hosted remote must already exist."""
        if not self.remote:
            raise ProductRepositoryError("no product remote configured")
        path = self.local_remote_path()
        if path is None:
            return
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "init", "--bare", "-q", str(path)],
                           check=True, capture_output=True, text=True)

    def push(self, commit: str, branch: str = "main") -> None:
        if not self.remote:
            raise ProductRepositoryError("no product remote configured")
        if not commit:
            raise ProductRepositoryError("no product commit to push")
        # Push the exact intended commit, never a possibly-stale HEAD.
        proc = self._git("push", "--quiet", self.remote, f"{commit}:refs/heads/{branch}",
                         check=False)
        if proc.returncode != 0:
            raise ProductRepositoryError(
                f"push to the product remote failed: {(proc.stderr or proc.stdout)[-500:]}")

    def verify_remote(self, commit: str, required_files: list[str],
                      branch: str = "main") -> str:
        """The remote branch must point at the exact commit and contain the files.

        Returns the verified remote SHA.
        """
        if not self.remote:
            raise ProductRepositoryError("no product remote configured")
        listing = self._git("ls-remote", self.remote, f"refs/heads/{branch}").stdout.split()
        remote_sha = listing[0] if listing else ""
        if remote_sha != commit:
            raise ProductRepositoryError(
                f"remote branch {branch} is {remote_sha or 'missing'}, expected {commit}")
        self._git("fetch", "--quiet", self.remote, branch)
        fetched = self._git("rev-parse", "FETCH_HEAD").stdout.strip()
        if fetched != commit:
            raise ProductRepositoryError(
                f"fetched commit {fetched or 'missing'} does not match {commit}")
        for name in required_files:
            if self._git("cat-file", "-e", f"{commit}:{name}", check=False).returncode != 0:
                raise ProductRepositoryError(f"remote commit is missing {name}")
        return remote_sha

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
                raise ProductContentConflict(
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
