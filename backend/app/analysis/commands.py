"""The only install and build commands we will run in a sandbox. They come from this allowlist,
never from strings found in a repository or from a model's answer."""

import re

_INSTALL = re.compile(
    r"^(npm ci|npm install"
    r"|pnpm install( --frozen-lockfile)?"
    r"|yarn install( --frozen-lockfile| --immutable)?)$"
)
_BUILD = re.compile(r"^(npm|pnpm|yarn) run build$")


def is_allowed_install(command: str | None) -> bool:
    return bool(command and _INSTALL.match(command))


def is_allowed_build(command: str | None) -> bool:
    return bool(command and _BUILD.match(command))
