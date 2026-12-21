import json
from pathlib import Path

import pytest

from app.analysis.detect import MAX_READ_BYTES, analyze_source
from app.analysis.models import Confidence, Framework, PackageManager
from app.analysis.patching import apply_patch

FIXTURES = Path(__file__).resolve().parents[2] / "evals" / "fixtures"


def write_tree(root: Path, files: dict[str, str | dict]) -> Path:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(content) if isinstance(content, dict) else content)
    return root


def pkg(**kw) -> dict:
    return {"name": "x", "scripts": {"build": "vite build"}, **kw}


# ---- the committed fixtures --------------------------------------------------------------------


def test_vite_fixture() -> None:
    plan = analyze_source(FIXTURES / "vite-app")
    assert plan.supported and plan.framework == Framework.VITE
    assert plan.package_manager == PackageManager.NPM
    assert (plan.install_command, plan.build_command) == ("npm ci", "npm run build")
    assert plan.output_dir == "dist"
    assert plan.required_public_env_vars == ["VITE_SITE_NAME"]
    assert plan.proposed_fixes == [] and plan.confidence == Confidence.HIGH


def test_plain_html_fixture() -> None:
    plan = analyze_source(FIXTURES / "plain-html")
    assert plan.supported and plan.framework == Framework.PLAIN_HTML
    assert plan.install_command is None and plan.build_command is None
    assert plan.output_dir == "." and plan.confidence == Confidence.HIGH


def test_backend_fixture_is_unsupported_with_a_plain_reason() -> None:
    plan = analyze_source(FIXTURES / "needs-backend")
    assert not plan.supported
    reason = plan.unsupported_reason or ""
    assert "Express" in reason and "PostgreSQL" in reason and "DATABASE_URL" in reason
    assert plan.confidence == Confidence.HIGH  # being sure it cannot work is a confident answer


def test_broken_build_fixture_analyses_fine_because_it_only_fails_to_build() -> None:
    plan = analyze_source(FIXTURES / "broken-build")
    assert plan.supported and plan.framework == Framework.VITE and plan.build_command


def test_analysis_is_deterministic() -> None:
    assert analyze_source(FIXTURES / "vite-app") == analyze_source(FIXTURES / "vite-app")


# ---- package managers -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("lockfile", "manager", "install", "build"),
    [
        ("package-lock.json", PackageManager.NPM, "npm ci", "npm run build"),
        ("pnpm-lock.yaml", PackageManager.PNPM, "pnpm install --frozen-lockfile", "pnpm run build"),
        ("yarn.lock", PackageManager.YARN, "yarn install --frozen-lockfile", "yarn run build"),
    ],
)
def test_lockfile_decides_the_package_manager(
    tmp_path: Path, lockfile: str, manager: PackageManager, install: str, build: str
) -> None:
    write_tree(tmp_path, {"package.json": pkg(devDependencies={"vite": "^7"}), lockfile: ""})
    plan = analyze_source(tmp_path)
    assert (plan.package_manager, plan.install_command, plan.build_command) == (
        manager,
        install,
        build,
    )
    assert plan.confidence == Confidence.HIGH


def test_no_lockfile_uses_npm_install_with_medium_confidence(tmp_path: Path) -> None:
    write_tree(tmp_path, {"package.json": pkg(devDependencies={"vite": "^7"})})
    plan = analyze_source(tmp_path)
    assert plan.install_command == "npm install" and plan.confidence == Confidence.MEDIUM


def test_yarn_berry_uses_immutable(tmp_path: Path) -> None:
    write_tree(
        tmp_path,
        {
            "package.json": pkg(devDependencies={"vite": "^7"}, packageManager="yarn@4.1.0"),
            "yarn.lock": "",
        },
    )
    assert analyze_source(tmp_path).install_command == "yarn install --immutable"


def test_package_manager_field_without_a_lockfile(tmp_path: Path) -> None:
    write_tree(
        tmp_path, {"package.json": pkg(devDependencies={"vite": "^7"}, packageManager="pnpm@9.0.0")}
    )
    plan = analyze_source(tmp_path)
    assert plan.package_manager == PackageManager.PNPM and plan.install_command == "pnpm install"


# ---- frameworks and output folders ---------------------------------------------------------------


def test_create_react_app(tmp_path: Path) -> None:
    write_tree(
        tmp_path,
        {
            "package.json": pkg(dependencies={"react-scripts": "5", "react": "18"}),
            "package-lock.json": "",
        },
    )
    plan = analyze_source(tmp_path)
    assert plan.framework == Framework.CRA and plan.output_dir == "build"


def test_vite_custom_out_dir(tmp_path: Path) -> None:
    write_tree(
        tmp_path,
        {
            "package.json": pkg(devDependencies={"vite": "^7"}),
            "package-lock.json": "",
            "vite.config.js": "export default { build: { outDir: './public_html' } }\n",
        },
    )
    assert analyze_source(tmp_path).output_dir == "public_html"


@pytest.mark.parametrize("out_dir", ["../outside", "/etc", "a b", "$(whoami)"])
def test_unsafe_output_dir_is_dropped_not_trusted(tmp_path: Path, out_dir: str) -> None:
    write_tree(
        tmp_path,
        {
            "package.json": pkg(devDependencies={"vite": "^7"}),
            "package-lock.json": "",
            "vite.config.js": f"export default {{ build: {{ outDir: '{out_dir}' }} }}\n",
        },
    )
    plan = analyze_source(tmp_path)
    assert plan.output_dir is None and plan.confidence == Confidence.LOW
    assert any("not a plain relative path" in n for n in plan.notes)


def test_astro_static(tmp_path: Path) -> None:
    write_tree(
        tmp_path,
        {
            "package.json": pkg(dependencies={"astro": "5"}),
            "package-lock.json": "",
            "astro.config.mjs": "export default {}\n",
        },
    )
    plan = analyze_source(tmp_path)
    assert plan.supported and plan.framework == Framework.ASTRO and plan.output_dir == "dist"


def test_astro_server_output_is_unsupported(tmp_path: Path) -> None:
    write_tree(
        tmp_path,
        {
            "package.json": pkg(dependencies={"astro": "5"}),
            "astro.config.mjs": "export default { output: 'server' }\n",
        },
    )
    plan = analyze_source(tmp_path)
    assert not plan.supported and "Astro" in (plan.unsupported_reason or "")


def test_unknown_project_is_low_confidence_not_unsupported(tmp_path: Path) -> None:
    write_tree(tmp_path, {"package.json": {"name": "x", "scripts": {"build": "make site"}}})
    plan = analyze_source(tmp_path)
    assert plan.supported and plan.framework == Framework.UNKNOWN
    assert plan.build_command == "npm run build" and plan.confidence == Confidence.LOW


def test_empty_repo_is_low_confidence(tmp_path: Path) -> None:
    plan = analyze_source(tmp_path)
    assert plan.supported and plan.framework == Framework.UNKNOWN
    assert plan.build_command is None and plan.confidence == Confidence.LOW


def test_package_json_with_no_build_script_next_to_an_index_is_plain_html(tmp_path: Path) -> None:
    write_tree(tmp_path, {"package.json": {"name": "x"}, "index.html": "<h1>hi</h1>"})
    assert analyze_source(tmp_path).framework == Framework.PLAIN_HTML


def test_missing_build_script_is_explained(tmp_path: Path) -> None:
    write_tree(tmp_path, {"package.json": {"devDependencies": {"vite": "^7"}}})
    plan = analyze_source(tmp_path)
    assert plan.build_command is None and any("build" in n for n in plan.notes)
    assert plan.confidence == Confidence.LOW


def test_old_node_version_is_mentioned(tmp_path: Path) -> None:
    write_tree(
        tmp_path,
        {"package.json": pkg(devDependencies={"vite": "^7"}), ".nvmrc": "v16.20.0\n"},
    )
    assert any("Node 16" in n for n in analyze_source(tmp_path).notes)


# ---- Vite base-path fix -------------------------------------------------------------------------


def vite_with_config(tmp_path: Path, config: str) -> Path:
    return write_tree(
        tmp_path,
        {
            "package.json": pkg(devDependencies={"vite": "^7"}),
            "package-lock.json": "",
            "vite.config.js": config,
        },
    )


def test_vite_subfolder_base_gets_a_fix_that_applies_cleanly(tmp_path: Path) -> None:
    config = (
        "import { defineConfig } from 'vite'\n\n"
        "export default defineConfig({\n  base: '/my-repo/',\n  plugins: [],\n})\n"
    )
    vite_with_config(tmp_path, config)
    plan = analyze_source(tmp_path)
    (fix,) = plan.proposed_fixes
    assert fix.id == "vite-base-path" and "/my-repo/" in fix.description
    apply_patch(fix.patch, tmp_path)
    patched = (tmp_path / "vite.config.js").read_text()
    assert "base: '/'," in patched and "plugins: []" in patched
    assert "/my-repo/" not in patched
    assert analyze_source(tmp_path).proposed_fixes == []  # nothing left to fix


@pytest.mark.parametrize("base", ["'/'", "'./'", "''", "process.env.BASE"])
def test_vite_bases_that_already_work_get_no_fix(tmp_path: Path, base: str) -> None:
    vite_with_config(tmp_path, f"export default {{\n  base: {base},\n}}\n")
    assert analyze_source(tmp_path).proposed_fixes == []


# ---- Next.js -----------------------------------------------------------------------------------


def next_tree(tmp_path: Path, extra: dict[str, str] | None = None) -> Path:
    files: dict[str, str | dict] = {
        "package.json": pkg(dependencies={"next": "15", "react": "19"}),
        "package-lock.json": "",
        "app/page.tsx": "export default function Page() { return <h1>hi</h1> }\n",
    }
    files.update(extra or {})
    return write_tree(tmp_path, files)


def test_next_without_a_config_gets_one(tmp_path: Path) -> None:
    next_tree(tmp_path)
    plan = analyze_source(tmp_path)
    assert plan.supported and plan.framework == Framework.NEXT and plan.output_dir == "out"
    (fix,) = plan.proposed_fixes
    assert fix.id == "next-static-export"
    apply_patch(fix.patch, tmp_path)
    assert "output: 'export'" in (tmp_path / "next.config.mjs").read_text()


def test_next_config_is_patched_in_place(tmp_path: Path) -> None:
    config = (
        "/** @type {import('next').NextConfig} */\n"
        "const nextConfig = {\n  reactStrictMode: true,\n}\n\n"
        "export default nextConfig\n"
    )
    next_tree(tmp_path, {"next.config.mjs": config})
    (fix,) = analyze_source(tmp_path).proposed_fixes
    apply_patch(fix.patch, tmp_path)
    patched = (tmp_path / "next.config.mjs").read_text()
    assert "output: 'export'" in patched and "reactStrictMode: true" in patched
    assert analyze_source(tmp_path).proposed_fixes == []


def test_next_already_exporting_needs_no_fix(tmp_path: Path) -> None:
    next_tree(tmp_path, {"next.config.js": "module.exports = {\n  output: 'export',\n}\n"})
    plan = analyze_source(tmp_path)
    assert plan.proposed_fixes == [] and plan.confidence == Confidence.HIGH


def test_next_config_we_cannot_patch_is_explained(tmp_path: Path) -> None:
    next_tree(tmp_path, {"next.config.js": "module.exports = withPlugins([a, b], baseConfig)\n"})
    plan = analyze_source(tmp_path)
    assert plan.proposed_fixes == [] and plan.confidence == Confidence.MEDIUM
    assert any("cannot change automatically" in n for n in plan.notes)


@pytest.mark.parametrize(
    ("files", "phrase"),
    [
        ({"app/api/users/route.ts": "export async function GET() {}\n"}, "API routes"),
        ({"pages/api/hello.js": "export default () => {}\n"}, "API routes"),
        ({"middleware.ts": "export function middleware() {}\n"}, "middleware"),
        (
            {"pages/index.js": "export async function getServerSideProps() { return {} }\n"},
            "rendered on a server",
        ),
        ({"app/actions.ts": "'use server'\nexport async function save() {}\n"}, "server actions"),
        ({"app/dash/page.tsx": "export const dynamic = 'force-dynamic'\n"}, "forced to render"),
        ({"app/x.ts": "import { cookies } from 'next/headers'\n"}, "cookies or headers"),
    ],
)
def test_next_server_features_are_unsupported(
    tmp_path: Path, files: dict[str, str], phrase: str
) -> None:
    next_tree(tmp_path, files)
    plan = analyze_source(tmp_path)
    assert not plan.supported and phrase in (plan.unsupported_reason or "")


# ---- other backend signals --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("filename", "phrase"),
    [
        ("requirements.txt", "Python"),
        ("manage.py", "Django"),
        ("Gemfile", "Ruby"),
        ("go.mod", "Go"),
        ("composer.json", "PHP"),
    ],
)
def test_other_language_backends_are_unsupported(
    tmp_path: Path, filename: str, phrase: str
) -> None:
    write_tree(tmp_path, {filename: "x", "index.html": "<h1>hi</h1>"})
    plan = analyze_source(tmp_path)
    assert not plan.supported and phrase in (plan.unsupported_reason or "")


def test_server_libraries_only_count_as_runtime_dependencies(tmp_path: Path) -> None:
    write_tree(
        tmp_path,
        {
            "package.json": pkg(devDependencies={"vite": "^7", "express": "4"}),
            "package-lock.json": "",
        },
    )
    assert analyze_source(tmp_path).supported  # a dev-only dependency is tooling, not a server


def test_private_env_names_make_a_project_unsupported_but_public_ones_do_not(
    tmp_path: Path,
) -> None:
    write_tree(
        tmp_path,
        {
            "package.json": pkg(devDependencies={"vite": "^7"}),
            "package-lock.json": "",
            ".env.example": "VITE_PUBLIC_THING=1\nSTRIPE_SECRET_KEY=sk_live_abc123\nAPI_KEY=\n",
        },
    )
    plan = analyze_source(tmp_path)
    assert not plan.supported and "STRIPE_SECRET_KEY" in (plan.unsupported_reason or "")
    assert "sk_live_abc123" not in plan.model_dump_json()  # names only, never values


def test_a_generic_api_key_name_alone_is_not_treated_as_a_backend(tmp_path: Path) -> None:
    write_tree(
        tmp_path,
        {
            "package.json": pkg(devDependencies={"vite": "^7"}),
            "package-lock.json": "",
            ".env.example": "VITE_MAPS_KEY=\nAPI_KEY=\n",
        },
    )
    assert analyze_source(tmp_path).supported


# ---- public environment variables -------------------------------------------------------------


def test_public_env_vars_found_in_env_files_and_source(tmp_path: Path) -> None:
    write_tree(
        tmp_path,
        {
            "package.json": pkg(devDependencies={"vite": "^7"}),
            "package-lock.json": "",
            ".env.example": "VITE_FROM_ENV=\nNOT_PUBLIC=1\n",
            "src/main.js": (
                "const a = import.meta.env.VITE_FROM_CODE\n"
                "const b = process.env.NEXT_PUBLIC_X\n"
                "const c = process.env.SECRET_THING\n"
            ),
        },
    )
    assert analyze_source(tmp_path).required_public_env_vars == [
        "NEXT_PUBLIC_X",
        "VITE_FROM_CODE",
        "VITE_FROM_ENV",
    ]


# ---- hostile input ----------------------------------------------------------------------------


def test_symlinked_package_json_is_ignored(tmp_path: Path) -> None:
    secret = tmp_path.parent / "host-secret.json"
    secret.write_text('{"dependencies": {"express": "4"}}')
    (tmp_path / "package.json").symlink_to(secret)
    write_tree(tmp_path, {"index.html": "<h1>hi</h1>"})
    plan = analyze_source(tmp_path)
    assert plan.framework == Framework.PLAIN_HTML and plan.supported  # the link was not read


def test_oversized_package_json_is_ignored(tmp_path: Path) -> None:
    write_tree(tmp_path, {"package.json": " " * (MAX_READ_BYTES + 1) + "{}", "index.html": "x"})
    assert analyze_source(tmp_path).framework == Framework.PLAIN_HTML


def test_invalid_json_does_not_crash(tmp_path: Path) -> None:
    write_tree(tmp_path, {"package.json": "{not json", "index.html": "x"})
    plan = analyze_source(tmp_path)
    assert plan.supported and any("could not be read" in n for n in plan.notes)


@pytest.mark.parametrize("content", ["[]", "null", '"text"', "42"])
def test_package_json_of_the_wrong_shape_does_not_crash(tmp_path: Path, content: str) -> None:
    write_tree(tmp_path, {"package.json": content, "index.html": "x"})
    assert analyze_source(tmp_path).supported


def test_symlinked_directories_are_not_scanned(tmp_path: Path, tmp_path_factory) -> None:
    outside = tmp_path_factory.mktemp("outside")
    (outside / "leak.js").write_text("const x = import.meta.env.VITE_LEAKED_FROM_OUTSIDE\n")
    write_tree(
        tmp_path,
        {"package.json": pkg(devDependencies={"vite": "^7"}), "package-lock.json": ""},
    )
    (tmp_path / "src").symlink_to(outside, target_is_directory=True)
    assert "VITE_LEAKED_FROM_OUTSIDE" not in analyze_source(tmp_path).required_public_env_vars


def test_node_modules_is_never_scanned(tmp_path: Path) -> None:
    write_tree(
        tmp_path,
        {
            "package.json": pkg(devDependencies={"vite": "^7"}),
            "package-lock.json": "",
            "node_modules/lib/index.js": "const x = import.meta.env.VITE_FROM_DEPENDENCY\n",
        },
    )
    assert analyze_source(tmp_path).required_public_env_vars == []
