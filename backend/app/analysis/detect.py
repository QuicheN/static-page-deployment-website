"""Deterministic analysis of a repository's source tree.

This reads files and never runs anything from the repository. The tree is untrusted, so reads
skip symlinks, cap file sizes and file counts, and use only simple regular expressions.
"""

import json
import os
import re
from pathlib import Path
from typing import Any

from app.analysis.models import (
    AnalysisPlan,
    Confidence,
    Fix,
    Framework,
    PackageManager,
    is_public_env_name,
    is_safe_relative_path,
)
from app.analysis.patching import make_unified_diff

MAX_READ_BYTES = 1_000_000
MAX_SCAN_FILE_BYTES = 200_000
MAX_SCAN_FILES = 2_000
_SKIP_DIRS = {"node_modules", ".git", "dist", "build", ".next", "out", ".astro", ".svelte-kit"}
_SCAN_SUFFIXES = {
    ".js",
    ".jsx",
    ".ts",
    ".tsx",
    ".mjs",
    ".cjs",
    ".vue",
    ".svelte",
    ".astro",
    ".html",
}
_ENV_FILES = (
    ".env",
    ".env.example",
    ".env.sample",
    ".env.template",
    ".env.local.example",
    ".env.production",
    ".env.development",
)

# Server-side libraries: if one is a runtime dependency, the project is not a static site.
_SERVER_DEPENDENCIES = {
    "express": "the Express web server",
    "fastify": "the Fastify web server",
    "koa": "the Koa web server",
    "@hapi/hapi": "the hapi web server",
    "restify": "the Restify web server",
    "@nestjs/core": "NestJS",
    "@adonisjs/core": "AdonisJS",
    "sails": "Sails",
    "socket.io": "Socket.IO",
    "apollo-server": "an Apollo GraphQL server",
    "@apollo/server": "an Apollo GraphQL server",
    "graphql-yoga": "a GraphQL server",
    "mongoose": "a MongoDB database",
    "mongodb": "a MongoDB database",
    "pg": "a PostgreSQL database",
    "mysql": "a MySQL database",
    "mysql2": "a MySQL database",
    "sequelize": "a database (Sequelize)",
    "typeorm": "a database (TypeORM)",
    "@prisma/client": "a database (Prisma)",
    "knex": "a database (Knex)",
    "redis": "a Redis server",
    "ioredis": "a Redis server",
    "firebase-admin": "Firebase server access",
    "nodemailer": "sending email from a server",
    "stripe": "Stripe's server library",
    "jsonwebtoken": "server-side authentication",
    "passport": "server-side authentication",
    "next-auth": "server-side sign-in",
}
# Files that mean "this is an app in some other language, with a server".
_OTHER_BACKEND_FILES = {
    "manage.py": "a Django app",
    "requirements.txt": "a Python app",
    "Pipfile": "a Python app",
    "pyproject.toml": "a Python app",
    "Gemfile": "a Ruby app",
    "go.mod": "a Go app",
    "composer.json": "a PHP app",
    "pom.xml": "a Java app",
    "build.gradle": "a Java app",
    "Cargo.toml": "a Rust app",
}
_PRIVATE_ENV = re.compile(
    r"(SECRET|PRIVATE|PASSWORD|PASSWD|SERVICE_ROLE|DATABASE_URL|DB_URL|CONNECTION_STRING)"
)
_PUBLIC_ENV_USE = re.compile(
    r"(?:import\.meta\.env|process\.env)\.((?:VITE|NEXT_PUBLIC|PUBLIC|REACT_APP)_[A-Z0-9_]+)"
)
_ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")
_NEXT_SERVER_SIGNS = [
    (re.compile(r"\bgetServerSideProps\b"), "pages that are rendered on a server per request"),
    (re.compile(r"""^\s*['"]use server['"]""", re.M), "Next.js server actions"),
    (
        re.compile(r"""export\s+const\s+dynamic\s*=\s*['"]force-dynamic['"]"""),
        "pages forced to render on a server",
    ),
    (re.compile(r"""from\s+['"]next/headers['"]"""), "reading cookies or headers on a server"),
]
_VITE_BASE = re.compile(r"""^(\s*base\s*:\s*)(['"`])(/[^'"`]+)\2(\s*,?\s*)$""", re.M)
_NEXT_CONFIG_OPEN = re.compile(
    r"^(?:(?:const|let|var)\s+\w+(?:\s*:\s*[\w.<>]+)?\s*=\s*"
    r"|export\s+default\s+|module\.exports\s*=\s*)\{\s*$",
    re.M,
)


# ---- reading helpers (all treat the repo as hostile) -------------------------------------------


def _read(path: Path, limit: int = MAX_READ_BYTES) -> str | None:
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
            return None
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _exists(root: Path, name: str) -> bool:
    path = root / name
    return path.is_file() and not path.is_symlink()


def _first_existing(root: Path, names: list[str]) -> str | None:
    return next((n for n in names if _exists(root, n)), None)


def _source_files(root: Path) -> list[Path]:
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [
            d for d in dirnames if d not in _SKIP_DIRS and not (Path(dirpath) / d).is_symlink()
        ]
        for name in filenames:
            path = Path(dirpath) / name
            if path.suffix in _SCAN_SUFFIXES and not path.is_symlink():
                found.append(path)
                if len(found) >= MAX_SCAN_FILES:
                    return found
    return found


# ---- the analysis ------------------------------------------------------------------------------


def analyze_source(root: Path) -> AnalysisPlan:
    """Work out what a repository is and how to build it, from its files alone."""
    root = root.resolve()
    plan = AnalysisPlan()
    package = _load_package_json(root, plan)

    backend_reasons = _backend_reasons(root, package)
    framework = _detect_framework(root, package)
    plan.framework = framework

    if framework == Framework.NEXT:
        backend_reasons += _next_server_reasons(root)
    if framework == Framework.ASTRO:
        backend_reasons += _astro_server_reasons(root)
    backend_reasons += _private_env_reasons(root)

    plan.required_public_env_vars = _public_env_vars(root)

    if backend_reasons:
        unique = list(dict.fromkeys(backend_reasons))
        plan.unsupported_reason = (
            "This project looks like it needs a server, but we can only publish static sites. "
            "We found: " + "; ".join(unique[:5]) + "."
        )
        plan.confidence = Confidence.HIGH
        return plan

    if framework == Framework.PLAIN_HTML:
        plan.package_manager = PackageManager.NONE
        plan.output_dir = "."
        plan.confidence = Confidence.HIGH
        plan.notes.append("Plain HTML: nothing to build, the site is published as it is.")
        return plan

    _plan_node_project(root, package, plan)
    return plan


def _load_package_json(root: Path, plan: AnalysisPlan) -> dict[str, Any] | None:
    text = _read(root / "package.json")
    if text is None:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        plan.notes.append("package.json could not be read as JSON.")
        return None
    return data if isinstance(data, dict) else None


def _deps(package: dict[str, Any] | None, *sections: str) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for section in sections:
        value = (package or {}).get(section)
        if isinstance(value, dict):
            merged.update(value)
    return merged


def _detect_framework(root: Path, package: dict[str, Any] | None) -> Framework:
    deps = _deps(package, "dependencies", "devDependencies")
    if "next" in deps:
        return Framework.NEXT
    if "astro" in deps:
        return Framework.ASTRO
    if "react-scripts" in deps:
        return Framework.CRA
    if "vite" in deps:
        return Framework.VITE
    scripts = (package or {}).get("scripts")
    has_build = isinstance(scripts, dict) and "build" in scripts
    if _exists(root, "index.html") and not has_build:
        return Framework.PLAIN_HTML
    return Framework.UNKNOWN


# ---- "does it need a server?" ------------------------------------------------------------------


def _backend_reasons(root: Path, package: dict[str, Any] | None) -> list[str]:
    reasons: list[str] = []
    runtime = _deps(package, "dependencies")
    for name, what in _SERVER_DEPENDENCIES.items():
        if name in runtime:
            reasons.append(f"it uses {what} ({name})")
    for filename, what in _OTHER_BACKEND_FILES.items():
        if _exists(root, filename):
            reasons.append(f"it looks like {what} ({filename})")
    return reasons


def _next_server_reasons(root: Path) -> list[str]:
    reasons: list[str] = []
    for rel in ("app/api", "src/app/api", "pages/api", "src/pages/api"):
        if (root / rel).is_dir() and not (root / rel).is_symlink():
            reasons.append(f"it has API routes ({rel}/)")
    for name in ("middleware.ts", "middleware.js", "src/middleware.ts", "src/middleware.js"):
        if _exists(root, name):
            reasons.append("it uses Next.js middleware, which runs on a server")
    seen: set[str] = set()
    for path in _source_files(root):
        text = _read(path, MAX_SCAN_FILE_BYTES)
        if text is None:
            continue
        for pattern, what in _NEXT_SERVER_SIGNS:
            if what not in seen and pattern.search(text):
                seen.add(what)
                reasons.append(f"it uses {what}")
    return reasons


def _astro_server_reasons(root: Path) -> list[str]:
    config_name = _first_existing(root, ["astro.config.mjs", "astro.config.js", "astro.config.ts"])
    text = _read(root / config_name) if config_name else None
    if text and re.search(r"""output\s*:\s*['"](?:server|hybrid)['"]""", text):
        return ["Astro is set to render pages on a server (output: server/hybrid)"]
    return []


def _private_env_reasons(root: Path) -> list[str]:
    names: set[str] = set()
    for filename in _ENV_FILES:
        text = _read(root / filename)
        if text is None:
            continue
        for line in text.splitlines():
            match = _ENV_LINE.match(line)
            if (
                match
                and _PRIVATE_ENV.search(match.group(1))
                and not is_public_env_name(match.group(1))
            ):
                names.add(match.group(1))
    if not names:
        return []
    shown = ", ".join(sorted(names)[:3])
    return [f"it expects private settings that must stay secret ({shown})"]


def _public_env_vars(root: Path) -> list[str]:
    names: set[str] = set()
    for filename in _ENV_FILES:
        text = _read(root / filename)
        for line in (text or "").splitlines():
            match = _ENV_LINE.match(line)
            if match and is_public_env_name(match.group(1)):
                names.add(match.group(1))
    for path in _source_files(root):
        text = _read(path, MAX_SCAN_FILE_BYTES)
        for match in _PUBLIC_ENV_USE.finditer(text or ""):
            if is_public_env_name(match.group(1)):
                names.add(match.group(1))
    return sorted(names)


# ---- planning a Node project ------------------------------------------------------------------


def _plan_node_project(root: Path, package: dict[str, Any] | None, plan: AnalysisPlan) -> None:
    plan.package_manager = _package_manager(root, package)
    plan.install_command = _install_command(root, package, plan.package_manager)
    scripts = (package or {}).get("scripts")
    has_build = isinstance(scripts, dict) and isinstance(scripts.get("build"), str)
    if has_build:
        plan.build_command = f"{plan.package_manager.value} run build"
    else:
        plan.notes.append("There is no 'build' script in package.json.")

    framework = plan.framework
    if framework == Framework.VITE:
        plan.output_dir = (
            _configured_out_dir(
                root, ["vite.config.js", "vite.config.mjs", "vite.config.ts", "vite.config.mts"]
            )
            or "dist"
        )
        _propose_vite_base_fix(root, plan)
    elif framework == Framework.CRA:
        plan.output_dir = "build"
    elif framework == Framework.ASTRO:
        plan.output_dir = (
            _configured_out_dir(
                root, ["astro.config.mjs", "astro.config.js", "astro.config.ts"], key="outDir"
            )
            or "dist"
        )
    elif framework == Framework.NEXT:
        plan.output_dir = "out"
        _propose_next_export_fix(root, plan)

    if (
        plan.output_dir is not None
        and plan.output_dir != "."
        and not is_safe_relative_path(plan.output_dir)
    ):
        plan.notes.append("The output folder in the project's config is not a plain relative path.")
        plan.output_dir = None

    _add_node_version_note(root, plan)
    plan.confidence = _confidence(root, plan, has_build)


def _package_manager(root: Path, package: dict[str, Any] | None) -> PackageManager:
    if _exists(root, "pnpm-lock.yaml"):
        return PackageManager.PNPM
    if _exists(root, "yarn.lock"):
        return PackageManager.YARN
    if _exists(root, "package-lock.json"):
        return PackageManager.NPM
    declared = str((package or {}).get("packageManager", ""))
    for manager in (PackageManager.PNPM, PackageManager.YARN):
        if declared.startswith(manager.value + "@"):
            return manager
    return PackageManager.NPM


def _install_command(root: Path, package: dict[str, Any] | None, manager: PackageManager) -> str:
    if manager == PackageManager.PNPM:
        return (
            "pnpm install --frozen-lockfile" if _exists(root, "pnpm-lock.yaml") else "pnpm install"
        )
    if manager == PackageManager.YARN:
        declared = str((package or {}).get("packageManager", ""))
        berry = _exists(root, ".yarnrc.yml") or re.match(r"yarn@[2-9]", declared)
        if not _exists(root, "yarn.lock"):
            return "yarn install"
        return "yarn install --immutable" if berry else "yarn install --frozen-lockfile"
    return "npm ci" if _exists(root, "package-lock.json") else "npm install"


def _configured_out_dir(root: Path, config_names: list[str], key: str = "outDir") -> str | None:
    name = _first_existing(root, config_names)
    text = _read(root / name) if name else None
    match = re.search(rf"""{key}\s*:\s*['"]([^'"]+)['"]""", text or "")
    if not match:
        return None
    return match.group(1).removeprefix("./").rstrip("/") or None


def _propose_vite_base_fix(root: Path, plan: AnalysisPlan) -> None:
    name = _first_existing(
        root, ["vite.config.js", "vite.config.mjs", "vite.config.ts", "vite.config.mts"]
    )
    text = _read(root / name) if name else None
    if not name or text is None:
        return
    match = _VITE_BASE.search(text)
    if not match:
        return
    old_base = match.group(3)
    new_text = _VITE_BASE.sub(
        lambda m: f"{m.group(1)}{m.group(2)}/{m.group(2)}{m.group(4)}", text, count=1
    )
    plan.proposed_fixes.append(
        Fix(
            id="vite-base-path",
            title="Serve the site from the root of its address",
            description=(
                f"Your Vite config sets the site's base path to '{old_base}', which is meant for a "
                "site that lives in a sub-folder (like GitHub Pages). On your own hosting account "
                "the site lives at the root, so its scripts and styles would not be found. "
                "This changes it to '/'."
            ),
            patch=make_unified_diff(name, text, new_text),
        )
    )


def _propose_next_export_fix(root: Path, plan: AnalysisPlan) -> None:
    name = _first_existing(root, ["next.config.mjs", "next.config.js", "next.config.ts"])
    text = _read(root / name) if name else None
    if text is not None and re.search(r"""output\s*:\s*['"]export['"]""", text):
        return  # already exports a static site
    description = (
        "Next.js apps build for a server by default. This tells Next.js to produce a plain "
        "static site (an 'out' folder) instead, and turns off image resizing, which needs a server."
    )
    if name is None:
        patch = make_unified_diff(
            "next.config.mjs",
            None,
            "/** @type {import('next').NextConfig} */\n"
            "const nextConfig = {\n"
            "  output: 'export',\n"
            "  images: { unoptimized: true },\n"
            "};\n\n"
            "export default nextConfig;\n",
        )
    elif text is None:
        plan.notes.append(f"{name} could not be read, so we cannot add output: 'export' to it.")
        return
    else:
        match = _NEXT_CONFIG_OPEN.search(text)
        if match is None:
            plan.notes.append(
                f"{name} has a shape we cannot change automatically. Next.js needs "
                "output: 'export' to produce a static site."
            )
            return
        insert = "  output: 'export',\n" + (
            "" if "images" in text else "  images: { unoptimized: true },\n"
        )
        new_text = text[: match.end()] + "\n" + insert.rstrip("\n") + text[match.end() :]
        patch = make_unified_diff(name, text, new_text)
    plan.proposed_fixes.append(
        Fix(
            id="next-static-export",
            title="Build Next.js as a static site",
            description=description,
            patch=patch,
        )
    )


def _add_node_version_note(root: Path, plan: AnalysisPlan) -> None:
    text = _read(root / ".nvmrc")
    match = re.match(r"\s*v?(\d+)", text or "")
    if match and int(match.group(1)) != 22:
        plan.notes.append(
            f"The project asks for Node {match.group(1)} (.nvmrc); we build with Node 22, "
            "which can matter for older projects."
        )


def _confidence(root: Path, plan: AnalysisPlan, has_build: bool) -> Confidence:
    if plan.framework == Framework.UNKNOWN or not has_build or plan.output_dir is None:
        return Confidence.LOW
    needs_manual_fix = (
        plan.framework == Framework.NEXT
        and not plan.proposed_fixes
        and any("cannot change automatically" in n for n in plan.notes)
    )
    has_lockfile = any(
        _exists(root, f) for f in ("package-lock.json", "pnpm-lock.yaml", "yarn.lock")
    )
    if needs_manual_fix or not has_lockfile:
        return Confidence.MEDIUM
    return Confidence.HIGH
