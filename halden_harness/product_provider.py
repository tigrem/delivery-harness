from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Protocol

from .product_repo import ProductRepository


class ProductProviderError(RuntimeError):
    pass


_TOKEN_RE = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{10,}|github_pat_[A-Za-z0-9_]{10,}|Bearer\s+\S+)", re.I)


def _redact_cli(text: str) -> str:
    return _TOKEN_RE.sub("[redacted]", text or "")


def _resolve_gh(gh: str) -> str:
    """PATH first, then the documented Windows install location."""
    found = shutil.which(gh)
    if found:
        return found
    if gh == "gh" and os.name == "nt":
        program_files = os.environ.get("ProgramFiles") or os.environ.get("ProgramW6432") or ""
        if program_files:
            candidate = Path(program_files) / "GitHub CLI" / "gh.exe"
            if candidate.exists():
                return str(candidate)
    return ""


class RepositoryProvider(Protocol):
    def ensure_repository(self, repo: ProductRepository) -> None: ...
    def create_issue(self, repo: ProductRepository, *, title: str, body: str) -> str: ...
    def publish(self, repo: ProductRepository, commit: str,
                required_files: list[str]) -> bool: ...


class LocalProvider:
    """For product remotes that are local bare repositories."""

    def ensure_repository(self, repo: ProductRepository) -> None:
        repo.ensure_remote()

    def create_issue(self, repo: ProductRepository, *, title: str, body: str) -> str:
        # Issue records are committed as files by ProductRepository.
        return ""

    def publish(self, repo: ProductRepository, commit: str,
                required_files: list[str]) -> bool:
        repo.push()
        repo.verify_remote(commit, required_files)
        return True


def _slug(url: str) -> str:
    value = (url or "").strip().rstrip("/")
    if value.endswith(".git"):
        value = value[:-4]
    value = value.replace("\\", "/").replace(":", "/")
    parts = [p for p in value.split("/")
             if p and p.lower() not in ("https", "http", "ssh", "git", "git@")]
    if len(parts) < 2:
        raise ProductProviderError(f"cannot derive a repository slug from {url!r}")
    return "/".join(parts[-2:])


class GhCliProvider:
    """Repository and issue operations through the authenticated GitHub CLI."""

    def __init__(self, gh: str = "gh"):
        self.gh = _resolve_gh(gh)
        if not self.gh:
            raise ProductProviderError(
                "GitHub CLI (gh) is not installed; hosted product repositories "
                "cannot be created or managed")

    def _run(self, *args: str) -> str:
        proc = subprocess.run([self.gh, *args], text=True, capture_output=True)
        if proc.returncode != 0:
            detail = _redact_cli((proc.stderr or proc.stdout or "").strip())[:300]
            raise ProductProviderError(f"gh {args[0]} {args[1] if len(args) > 1 else ''} failed: {detail}")
        return proc.stdout.strip()

    def ensure_repository(self, repo: ProductRepository) -> None:
        slug = _slug(repo.url)
        view = subprocess.run([self.gh, "repo", "view", slug], text=True,
                              capture_output=True)
        if view.returncode == 0:
            return
        self._run("repo", "create", slug, "--private")

    def create_issue(self, repo: ProductRepository, *, title: str, body: str) -> str:
        slug = _slug(repo.url)
        return self._run("issue", "create", "-R", slug, "--title", title, "--body", body)

    def publish(self, repo: ProductRepository, commit: str,
                required_files: list[str]) -> bool:
        repo.push()
        repo.verify_remote(commit, required_files)
        return True


def provider_for(repo: ProductRepository) -> RepositoryProvider:
    if repo.local_remote_path() is not None:
        return LocalProvider()
    return GhCliProvider()
