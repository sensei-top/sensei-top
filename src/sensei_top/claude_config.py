"""Where the Claude credential, model and effort come from, and the models
the coach offers (``REPORT_MODELS``): the only place a metered credential is
resolved (AGENTS.md non-negotiable #5). It lives in core so ``config --json``
can report all of it with ``ai/`` absent; it resolves, it never calls. See
docs/llm.md, "Credential resolution".

Resolution order, first match wins:

1. ``ANTHROPIC_API_KEY`` in the environment.
2. The system keyring (``secrets.get("claude")``), where one exists.
3. ``[claude]`` in ``config.py::config_path()``'s file, written by ``sensei-top config
   --set-key`` only when there is no usable keyring.

Nothing here raises, because a feature this optional must never be what
breaks a request. With no key from any source the answer is the "not
configured" state (``None``), the way ``metagame/source.py`` treats an
unreachable host. A missing file says nothing; a file that does not parse
always logs a warning, and one with no key logs one only when no other
source supplied a key. Every caller handles ``None``: the generate routes
answer 503 and the dashboard falls back to the prompt/import path.

``load_coach()`` is the same resolution, with the ``[claude.coach]`` table's
``model``/``effort``/``web_search`` overriding the base ``[claude]`` values
for the coach report only. The other four ``POST .../narrative`` routes (the
match report, the leak finder, the deck guide and the RCQ guide) resolve
through ``ai/routes/narrative.py::require_credential``, which calls
``load()``, so this table never affects them.
"""

from __future__ import annotations

import logging
import os
import tomllib
from dataclasses import dataclass, replace
from pathlib import Path

from sensei_top import secrets
from sensei_top.config import config_path

log = logging.getLogger(__name__)

DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_EFFORT = "high"


@dataclass(frozen=True, slots=True)
class LLMConfig:
    api_key: str
    model: str = DEFAULT_MODEL
    effort: str = DEFAULT_EFFORT
    web_search: bool = True


def load() -> LLMConfig | None:
    """``None`` means "not configured" — a state every caller must handle,
    not an error any of them should raise past. The key comes from the
    environment, then the keyring, then the file; model and effort always come
    from the file's ``[claude]`` table (they are not secrets)."""
    path = config_path()
    claude = _read_claude_table(path)
    resolved = _resolve_key(path, claude, warn=True)
    if resolved is None:
        return None
    api_key, _source = resolved
    model = (claude or {}).get("model")
    effort = (claude or {}).get("effort")
    return LLMConfig(
        api_key=api_key,
        model=model if isinstance(model, str) and model else DEFAULT_MODEL,
        effort=effort if isinstance(effort, str) and effort else DEFAULT_EFFORT,
    )


def key_source() -> str | None:
    """Where the key ``load()`` would use comes from: ``"env"``,
    ``"keyring"`` or ``"file"``, or ``None`` when there is none. The same
    resolution as ``load()``, minus its warning about a file with no key:
    ``config --json`` asks this every time the shell reads its settings."""
    path = config_path()
    resolved = _resolve_key(path, _read_claude_table(path), warn=False)
    return None if resolved is None else resolved[1]


def _resolve_key(path: Path, claude: dict | None, *, warn: bool) -> tuple[str, str] | None:
    """``(key, source)``, first match wins: the environment, the keyring,
    the file's ``[claude]`` table."""
    env_key = os.environ.get("ANTHROPIC_API_KEY")
    if env_key:
        return env_key, "env"
    keyring_key = secrets.get(secrets.CLAUDE)
    if keyring_key:
        return keyring_key, "keyring"
    if claude is not None:
        file_key = claude.get("api_key")
        if isinstance(file_key, str) and file_key:
            return file_key, "file"
        if warn:
            # Only now, with no key from anywhere: a file without [claude] is
            # the normal state once the key lives in the keyring.
            log.warning("%s has no [claude] table with an api_key", path)
    return None


def load_coach() -> LLMConfig | None:
    """``load()``'s result with the ``[claude.coach]`` overrides applied, or
    ``None`` when there is no credential at all (same "no credential, no
    call" rule as every other route — AGENTS.md non-negotiable #5)."""
    base = load()
    if base is None:
        return None
    overrides = _load_coach_overrides()
    if overrides is None:
        return base
    model, effort, web_search = overrides
    return replace(
        base,
        model=model if model is not None else base.model,
        effort=effort if effort is not None else base.effort,
        web_search=web_search if web_search is not None else base.web_search,
    )


def _read_claude_table(path: Path) -> dict | None:
    """The ``[claude]`` table (``{}`` when the file has none), or ``None``
    when the file is missing or unreadable (the latter warns) — never
    raises."""
    if not path.exists():
        return None
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        log.warning("could not read %s: %s", path, exc)
        return None
    claude = data.get("claude")
    if not isinstance(claude, dict):
        return {}
    return claude


def _load_coach_overrides() -> tuple[str | None, str | None, bool | None] | None:
    """``(model, effort, web_search)``, each ``None`` when absent or
    malformed — never raises, same warn-and-fall-back posture as
    ``_read_claude_table``: a malformed value warns, an absent one does not.
    Returns ``None`` outright, without a warning, when the file is missing
    or there is no ``[claude.coach]`` table (the common case of a user who
    has never set a coach override); ``load_coach()`` then returns the base
    config unchanged, the same result as every override absent."""
    path = config_path()
    if not path.exists():
        return None
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        log.warning("could not read %s: %s", path, exc)
        return None

    claude = data.get("claude")
    if not isinstance(claude, dict):
        return None
    coach = claude.get("coach")
    if not isinstance(coach, dict):
        return None

    model = coach.get("model")
    if not (isinstance(model, str) and model):
        if "model" in coach:
            log.warning("%s's [claude.coach] model is not a valid string; ignoring", path)
        model = None

    effort = coach.get("effort")
    if not (isinstance(effort, str) and effort):
        if "effort" in coach:
            log.warning("%s's [claude.coach] effort is not a valid string; ignoring", path)
        effort = None

    web_search = coach.get("web_search")
    if not isinstance(web_search, bool):
        if "web_search" in coach:
            log.warning("%s's [claude.coach] web_search is not a valid boolean; ignoring", path)
        web_search = None

    return (model, effort, web_search)


# The models the coach's dashboard dropdown may ask ``write_report`` to use
# (``ai/routes/coach.py``'s ``POST .../narrative``), in the order the
# dropdown lists them, with display labels. Each one is priced
# (``ai/llm/client.py``'s ``_PRICES``), gets the dynamic-filtering search tool
# (``_DYNAMIC_FILTERING_MODELS`` there), and accepts what ``write_report``
# always sends: ``thinking={"type": "adaptive"}`` plus an explicit
# ``output_config.effort``. Haiku 4.5 is priced but deliberately excluded
# here — it rejects adaptive thinking and an explicit effort outright, so it
# can't take a coach call regardless of price. Opus 5.5's and Haiku 5.5's
# own default effort is ``medium``, but that default never applies: every
# call sends effort explicitly. The newest Opus, Fable and Haiku only; the
# older models stay priced, so a stored report or a config that names one
# still prices, and the page lists a configured model the dropdown lacks
# as an extra option.
REPORT_MODELS: dict[str, str] = {
    "claude-opus-5-5": "Opus 5.5",
    "claude-fable-5-2": "Fable 5.2",
    "claude-haiku-5-5": "Haiku 5.5",
}
