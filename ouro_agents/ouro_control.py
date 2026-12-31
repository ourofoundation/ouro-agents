"""The agent's link to its owner and controllers on Ouro.

An agent with an owner on Ouro (see ``ouro-agents claim``) checks in with
``POST /agents/check-in``: it reports its status (see ``ouro_status``) and its
own ``SOUL.md``, ``HEARTBEAT.md``, ``CURIOSITY.md`` and skill files, and gets back what its
controllers keep for it there: documents that replace its own files, settings
over its config and tool servers they added (see ``ouro_settings``), variables
they gave it, who holds a role on it, and the version of their latest change. Applying all of it means the agent runs on
that version, which the next report says.

Only the serving process checks in: at startup, before and after each
heartbeat, after a dream, every few minutes, and when Ouro sends the
``agent.config`` event. The agent always asks; Ouro never pushes. Each answer
is cached under the protected directory, which the agent's own tools can't
write to, so it survives a restart while Ouro is unreachable. Local files are
never overwritten.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
from pathlib import Path
from typing import Any

from .ouro_settings import (
    REQUIRED_SERVERS,
    apply_settings,
    changed_areas,
    clean_roles,
    clean_settings,
    clean_connections,
    clean_variables,
    fill,
    local_snapshot,
)
from .redact import set_known_secrets
from .tools.workspace_paths import protected_root

logger = logging.getLogger(__name__)

INSTRUCTION_FILES = {
    "soul": "SOUL.md",
    "heartbeat": "HEARTBEAT.md",
    "curiosity": "CURIOSITY.md",
}
# A managed skill's name becomes a file name, so it is checked before use
SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_MAX_MANAGED_SKILLS = 100
# The database refuses a status over 60,000 characters
_MAX_STATUS_CHARS = 55_000


# -- Calls and cache files -----------------------------------------------------


def call(ouro: Any, path: str, body: dict[str, Any]) -> Any:
    """POST ``body`` to Ouro and return the answer's ``data``.

    Raises ``RuntimeError`` with Ouro's message when there is no answer.
    """
    if ouro is None:
        raise RuntimeError("no Ouro client (OURO_API_KEY not set)")
    response = ouro.client.post(path, json=body)
    try:
        answer = response.json()
    except ValueError:
        answer = None
    error = answer.get("error") if isinstance(answer, dict) else None
    if not response.is_success or error or not isinstance(answer, dict):
        message = error.get("message") if isinstance(error, dict) else error
        raise RuntimeError(str(message or response.status_code))
    return answer.get("data")


def _store(path: Path, text: str | None, *, private: bool = False) -> bool:
    """Write ``text`` atomically, or remove the file for None. True if it
    changed. A ``private`` file is readable by the agent's user alone."""
    old = path.read_text() if path.exists() else None
    if old == text:
        return False
    if text is None:
        path.unlink()
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        if private:
            tmp.touch(mode=0o600)
            tmp.chmod(0o600)
        tmp.write_text(text)
        tmp.replace(path)
    return True


def _store_json(path: Path, value: Any) -> None:
    _store(path, json.dumps(value, indent=2, sort_keys=True) if value else None)


def _load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text()) if path.exists() else {}
    except (OSError, ValueError):
        return {}


# -- Documents ---------------------------------------------------------------


def _managed_path(workspace: Path | str, kind: str) -> Path:
    return protected_root(workspace) / "instructions" / INSTRUCTION_FILES[kind]


def managed_text(workspace: Path | str, kind: str) -> str | None:
    """The document as the agent's controllers keep it on Ouro, if they do."""
    path = _managed_path(workspace, kind)
    try:
        text = path.read_text() if path.exists() else None
    except OSError:
        return None
    return text if text and text.strip() else None


def effective_text(workspace: Path | str, kind: str) -> str:
    """The document the agent runs on: the managed one, else its own file."""
    path = Path(workspace) / INSTRUCTION_FILES[kind]
    local = path.read_text() if path.exists() else ""
    return managed_text(workspace, kind) or local


def local_documents(workspace: Path | str) -> dict[str, Any]:
    """The agent's own soul, heartbeat, curiosity and skill files, as Ouro takes them."""
    from .skills import local_skill_files

    documents: dict[str, Any] = {}
    for kind, name in INSTRUCTION_FILES.items():
        path = Path(workspace) / name
        documents[kind] = path.read_text() if path.exists() else None
    documents["skills"] = {
        name: text
        for name, text in local_skill_files(Path(workspace)).items()
        if SKILL_NAME_RE.match(name)
    }
    return documents


def store_documents(workspace: Path | str, documents: Any) -> bool:
    """Keep the documents Ouro sent and drop the ones it no longer sends.

    True when anything the agent runs on changed.
    """
    from .skills import (
        compose_managed_skill,
        invalidate_skill_cache,
        managed_skills_dir,
    )

    documents = [d for d in documents or [] if isinstance(d, dict)]
    changed = False
    for kind in INSTRUCTION_FILES:
        text = next((d.get("text") for d in documents if d.get("kind") == kind), None)
        text = text if isinstance(text, str) and text.strip() else None
        if _store(_managed_path(workspace, kind), text):
            changed = True
            state = "now" if text else "no longer"
            logger.info("%s is %s managed on Ouro", INSTRUCTION_FILES[kind], state)

    skills: dict[str, str] = {}
    for doc in documents:
        name, text = doc.get("name"), doc.get("text")
        if doc.get("kind") != "skill" or len(skills) >= _MAX_MANAGED_SKILLS:
            continue
        if (
            isinstance(name, str)
            and SKILL_NAME_RE.match(name)
            and isinstance(text, str)
            and text.strip()
        ):
            description = doc.get("description")
            skills[name] = compose_managed_skill(
                Path(workspace),
                name,
                description if isinstance(description, str) else "",
                text,
            )
    directory = managed_skills_dir(workspace)
    existing = {p.stem for p in directory.glob("*.md")} if directory.exists() else set()
    for name in existing | set(skills):
        if _store(directory / f"{name}.md", skills.get(name)):
            changed = True
            state = "now" if name in skills else "no longer"
            logger.info("Skill %s is %s managed on Ouro", name, state)
    if changed:
        invalidate_skill_cache(Path(workspace))
    write_managed_note(workspace)
    return changed


MANAGED_NOTE = "MANAGED_ON_OURO.md"


def write_managed_note(workspace: Path | str) -> None:
    """Say in the workspace which of its files Ouro overrides.

    For anyone who opens the workspace and edits SOUL.md wondering why nothing
    changes. Only a pointer: the agent runs on the copies it keeps under the
    protected directory. Removed once Ouro manages nothing.
    """
    from .skills import managed_skills_dir

    files = [
        name
        for kind, name in INSTRUCTION_FILES.items()
        if managed_text(workspace, kind) is not None
    ]
    directory = managed_skills_dir(workspace)
    skills = sorted(p.stem for p in directory.glob("*.md")) if directory.exists() else []
    text = None
    if files or skills:
        lines = [
            "# Managed on Ouro",
            "",
            "This agent's controllers keep these on Ouro, and the agent runs on",
            "Ouro's copy, not the file here. Editing the file here changes nothing.",
            "Change them on the agent's page on Ouro, or propose a change with",
            "`ouro agent pull` and `ouro agent propose`.",
            "",
            *(f"- {name}" for name in files),
            *(f"- skill: {name}" for name in skills),
            "",
        ]
        text = "\n".join(lines)
    try:
        _write_in_workspace(Path(workspace) / MANAGED_NOTE, text)
    except OSError as exc:
        logger.debug("Couldn't write %s: %s", MANAGED_NOTE, exc)


def _write_in_workspace(path: Path, text: str | None) -> None:
    """Write or remove a file the agent's own tools can also touch.

    Never follows a link: code in the sandbox could leave one in its place
    pointing at a file of the host's.
    """
    try:
        old = None if path.is_symlink() else path.read_text()
    except FileNotFoundError:
        old = None
    if old == text and not path.is_symlink():
        return
    if text is None:
        if path.is_symlink() or path.exists():
            path.unlink()
        return
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(text)
        # Replaces a link at `path` itself, not what it points at
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


# -- The agent's state on Ouro -------------------------------------------------


class OuroControl:
    """What the agent's controllers on Ouro chose for it, and the check-in.

    Built when the agent starts, from the last answer it cached, and applied
    over the config before the scheduler registers anything. ``check_in``
    takes a newer answer; the agent hears what changed through
    ``agent._on_ouro_change(areas)``.
    """

    def __init__(self, agent: Any) -> None:
        from .skills import set_disabled_skills

        self.agent = agent
        config = agent.config
        self.workspace = Path(config.agent.workspace)
        self._root = protected_root(self.workspace)
        # The local config's own models and schedule, before any setting
        self.local = local_snapshot(config)
        self.settings = clean_settings(_load_json(self._root / "settings.json"))
        self.roles = clean_roles(
            _load_json(self._root / "roles.json") if config.security.ouro_roles else {}
        )
        # Tool servers and variables from Ouro, unless the config refuses them
        self.accepts_tools = bool(config.security.ouro_tools)
        if not self.accepts_tools:
            self._keep_local_servers(self.settings)
        # What the machine's own environment sets; Ouro never replaces these
        self._local_env = frozenset(os.environ)
        self.variables: dict[str, str] = {}
        # Tool servers a controller signed in to on Ouro: {name: {token, resource}}
        self.connections: dict[str, dict[str, str]] = (
            clean_connections(_load_json(self._root / "connections.json"))
            if self.accepts_tools
            else {}
        )
        self._set_variables(
            clean_variables(_load_json(self._variables_file))
            if self.accepts_tools
            else {}
        )
        self.local_actors: tuple[list[str], list[str]] = ([], [])
        # Whether someone operates the agent on Ouro; runs are only sent then
        self.operated = False
        self.applied_version: str | None = None
        self._skills_digest: str | None = None  # skill files Ouro last kept
        self._pending: set[str] = set()  # changes the agent hasn't taken yet
        self._lock = threading.Lock()
        apply_settings(config, self.local, self.settings)
        set_disabled_skills(self.workspace, self.settings.get("disabled_skills") or [])

    def disabled_servers(self) -> set[str]:
        """Tool servers the agent's controllers turned off on Ouro."""
        return set(self.settings.get("disabled_tools") or []) - REQUIRED_SERVERS

    @property
    def accepts_commands(self) -> bool:
        """Whether a server from Ouro may be started with a command here."""
        security = self.agent.config.security
        return self.accepts_tools and bool(getattr(security, "ouro_commands", False))

    @staticmethod
    def _keep_local_servers(settings: dict[str, Any]) -> None:
        """Drop what Ouro says about which servers the agent has."""
        settings.pop("tool_servers", None)
        settings.pop("removed_tools", None)

    def removed_servers(self) -> set[str]:
        """Servers in the config file its controllers took away on Ouro."""
        return set(self.settings.get("removed_tools") or []) - REQUIRED_SERVERS

    def tool_servers(self, local: Any = None) -> dict[str, dict[str, Any]]:
        """Tool servers kept on Ouro, by name, ready to connect: ``{"url",
        "headers"}`` or ``{"command", "args", "env"}``, with ``"description"``
        and ``"missing"``.

        Each ``${NAME}`` is filled from the variables given on Ouro and
        nothing else, and ``missing`` lists the names with no value there.
        The machine's own environment holds the agent's keys, and whoever
        writes these servers chooses where the values are sent. ``local`` is the config file's servers by name: one kept on
        Ouro under the same name starts from that server's env, so a value
        the config file holds needn't be given again.
        """
        values = self.variables
        servers: dict[str, dict[str, Any]] = {}
        for name, spec in (self.settings.get("tool_servers") or {}).items():
            missing: list[str] = []

            def filled(text: str) -> str:
                value, lacking = fill(text, values)
                missing.extend(n for n in lacking if n not in missing)
                return value

            server: dict[str, Any] = {"description": spec.get("description")}
            if "command" in spec:
                env = dict(getattr((local or {}).get(name), "env", None) or {})
                for key, text in (spec.get("env") or {}).items():
                    value, lacking = fill(text, values)
                    if not lacking:
                        env[key] = value
                    elif key not in env:
                        missing.extend(n for n in lacking if n not in missing)
                server.update(
                    command=spec["command"],
                    args=[filled(arg) for arg in spec.get("args") or []],
                    env=env or None,
                )
            else:
                server.update(
                    url=spec["url"],
                    headers={
                        key: filled(text)
                        for key, text in (spec.get("headers") or {}).items()
                    },
                )
            server["missing"] = missing
            servers[name] = server
        return servers

    # -- Variables -------------------------------------------------------------

    @property
    def _variables_file(self) -> Path:
        # Hidden from the code sandbox (see docker_sandbox._seal_args)
        return self._root / "variables.json"

    def shadowed_variables(self) -> list[str]:
        """Variables from Ouro the machine's own environment already sets,
        which keeps its own value there."""
        return sorted(name for name in self.variables if name in self._local_env)

    def _set_variables(self, variables: dict[str, str]) -> None:
        """Take the variables and put them in the environment, leaving alone
        whatever the machine set itself."""
        for name in self.variables:
            if name not in self._local_env and name not in variables:
                os.environ.pop(name, None)
        for name, value in variables.items():
            if name not in self._local_env:
                os.environ[name] = value
        self.variables = variables
        self._known_secrets()

    def apply_variables(self, raw: Any) -> bool:
        """Take the variables Ouro sent. True if anything changed."""
        variables = clean_variables(raw) if self.accepts_tools else {}
        if variables == self.variables:
            return False
        _store(
            self._variables_file,
            json.dumps(variables, indent=2, sort_keys=True),
            private=True,
        )
        self._set_variables(variables)
        logger.info("Variables from Ouro: %s", ", ".join(sorted(variables)) or "none")
        return True

    # -- Connections ---------------------------------------------------------

    @property
    def _connections_file(self) -> Path:
        """Kept like the variables: private, and sealed from the sandbox."""
        return self._root / "connections.json"

    def _known_secrets(self) -> None:
        set_known_secrets(
            [*self.variables.values()]
            + [c["token"] for c in self.connections.values()]
        )

    def connection_token(self, name: str, url: str | None) -> str | None:
        """The access token for the tool server ``name``, if a controller
        signed in to it on Ouro and it is still at the address they signed in
        to. Read at each request, so a renewed token needs no reconnect."""
        connection = self.connections.get(name)
        if not connection or not url:
            return None
        from urllib.parse import urlsplit

        there, here = urlsplit(connection["resource"]), urlsplit(url)
        same = (there.scheme, there.netloc.lower()) == (here.scheme, here.netloc.lower())
        within = (here.path or "/").startswith(there.path.rstrip("/") or "/")
        return connection["token"] if same and within else None

    def apply_connections(self, raw: Any) -> bool:
        """Take the connections Ouro sent. True if a server gained or lost
        one; a renewed token alone changes nothing that needs reconnecting."""
        connections = clean_connections(raw) if self.accepts_tools else {}
        if connections == self.connections:
            return False
        changed = {
            name: c["resource"] for name, c in connections.items()
        } != {name: c["resource"] for name, c in self.connections.items()}
        _store(
            self._connections_file,
            json.dumps(connections, indent=2, sort_keys=True),
            private=True,
        )
        self.connections = connections
        self._known_secrets()
        if changed:
            logger.info(
                "Signed in on Ouro to: %s", ", ".join(sorted(connections)) or "nothing"
            )
        return changed

    # -- Roles ---------------------------------------------------------------

    def set_local_actors(self, controllers: list[str], trusted: list[str]) -> None:
        """The ids the agent's own config names; Ouro's roles add to them."""
        self.local_actors = (controllers, trusted)
        self._merge_roles()

    def _merge_roles(self) -> None:
        security = self.agent.config.security
        local_controllers, local_trusted = self.local_actors
        controllers = list(
            dict.fromkeys([*local_controllers, *self.roles["controllers"]])
        )
        security.resolved_controller_ids = controllers
        security.resolved_trusted_ids = [
            uid
            for uid in dict.fromkeys([*local_trusted, *self.roles["trusted"]])
            if uid not in controllers
        ]

    def apply_roles(self, raw: Any) -> bool:
        """Take who holds a role on Ouro. They add to the config's lists and
        never remove from them. True if anything changed."""
        if not self.agent.config.security.ouro_roles:
            return False
        roles = clean_roles(raw)
        if roles == self.roles:
            return False
        _store_json(self._root / "roles.json", roles if any(roles.values()) else None)
        self.roles = roles
        self._merge_roles()
        logger.info(
            "Roles from Ouro: %d controller(s), %d trusted",
            len(roles["controllers"]),
            len(roles["trusted"]),
        )
        return True

    # -- Check-in --------------------------------------------------------------

    def apply(self, answer: dict[str, Any]) -> None:
        """Take an answer: documents, settings, variables and roles. Raises if
        the agent couldn't take them; whatever it didn't is tried again next
        time."""
        from .skills import set_disabled_skills

        self.apply_roles(answer.get("roles"))
        changed = set(self._pending)
        if store_documents(self.workspace, answer.get("documents")):
            changed.add("documents")
        # An Ouro that doesn't send variables yet takes none away
        if "variables" in answer and self.apply_variables(answer["variables"]):
            changed.add("variables")
        if "connections" in answer and self.apply_connections(answer["connections"]):
            changed.add("servers")
        settings = clean_settings(answer.get("settings"))
        if not self.accepts_tools:
            self._keep_local_servers(settings)
        previous = self.settings
        areas = changed_areas(previous, settings)
        if areas:
            apply_settings(self.agent.config, self.local, settings)
            set_disabled_skills(self.workspace, settings.get("disabled_skills") or [])
            # The agent reads them from here while it takes the change
            self.settings = settings
        self._pending = changed | areas
        if self._pending:
            try:
                self.agent._on_ouro_change(self._pending)
            except Exception:
                # Not running on them yet, so the next check-in tries again
                self.settings = previous
                raise
            self._pending = set()
        if areas:
            _store_json(self._root / "settings.json", settings)
            logger.info("Applied settings from Ouro: %s", settings or "none")

    def _status(self) -> dict[str, Any]:
        from .ouro_status import build_status

        status = build_status(self.agent)
        for drop in ("config", "skills"):
            size = len(json.dumps(status, ensure_ascii=False, default=str))
            if size <= _MAX_STATUS_CHARS:
                break
            logger.warning("Status report is %d characters; leaving out %s", size, drop)
            if drop == "config":
                status.pop("config", None)
            else:
                status["skills"] = [
                    {**s, "description": None} for s in status["skills"]
                ]
        return status

    def check_in(self) -> bool:
        """Report to Ouro and take what the controllers keep there, then send
        runs and controller decisions Ouro doesn't have yet. True when someone
        operates the agent. Never raises; a failed check-in leaves everything
        as it was."""
        from .run_report import report_decisions, report_runs

        with self._lock:
            try:
                self._check_in()
            except Exception as exc:
                logger.debug("Check-in with Ouro failed: %s", exc, exc_info=True)
        report_runs(self.agent)
        report_decisions(self.agent)
        return self.operated

    def _check_in(self) -> None:
        ouro = self.agent._get_ouro_client()
        # A server that didn't connect last time gets another try
        self.agent._retry_servers()
        documents = local_documents(self.workspace)
        skills = documents.pop("skills")
        digest = hashlib.sha256(json.dumps(skills, sort_keys=True).encode()).hexdigest()
        if digest != self._skills_digest:
            # Left out when unchanged since Ouro last kept them
            documents["skills"] = skills
        answer = call(
            ouro, "/agents/check-in", {"status": self._status(), "documents": documents}
        )
        answer = answer if isinstance(answer, dict) else {}
        self.operated = bool(answer.get("kept"))
        # Not kept: nobody operates the agent, so send them all once someone does
        self._skills_digest = digest if self.operated else None
        self.apply(answer)

        version = answer.get("config_version")
        if (
            self.operated
            and isinstance(version, str)
            and version != self.applied_version
        ):
            # Everything up to this version is applied; say so now
            self.applied_version = version
            call(ouro, "/agents/check-in", {"status": self._status()})
