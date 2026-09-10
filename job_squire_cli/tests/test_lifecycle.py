# Copyright (C) 2026 D. Brandmeyer
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
#
"""Instance lifecycle core: create/start/stop/restart/status/remove.

FakeRuntime stands in for `docker`/`podman` end to end: it answers
`docker info` (runtime detection), `docker compose ... up/stop/start/
restart/create/down[/-v]` (flipping an in-memory container state keyed by
compose project name, and tracking each project's `{project}-data` named
volume in `self.volumes` -- created on up/create, dropped by `down -v`),
`docker volume ls --filter name=.../rm` (ops/lifecycle.py's leftover-volume
check on `create` and cleanup sweep on `remove`, both against that same
`self.volumes` set), `docker inspect --format {{json .State}}` (reading
container state back), `docker logs` (a per-container log buffer, the
channel the startup guard's FATAL lines travel through), and -- since
/data is a named Docker volume, not a host bind mount (ops/compose.py) --
`docker exec ... python -m app.backup_cli` (ops/backup.py's backup path),
`docker exec ... python -m app.secrets_copy_cli` (ops/secrets_copy.py's
`copy_db_settings`, dispatched to `_dump_like_container_cli`/
`_apply_like_container_cli` from tests/test_secrets_copy.py -- the same
fakes that module's own tests use), and `docker cp` (ops/backup.py's
restore path). Since there's no real container to hold a real volume's
file contents, FakeRuntime keeps using the instance's own `data/`
directory on the tmp_path filesystem as its stand-in for "whatever the
named volume contains": `exec app.backup_cli` tars up whatever's there
(minus `.env`, mirroring app/backup_cli.py's `include_env=False`) instead
of talking to a real container, `exec app.secrets_copy_cli` reads/writes
that same fake volume's `job-squire.db` instead of a real container's, and
`cp` copies into it directly instead of shelling out. On a successful
`up`, it also creates a minimal sqlite database there -- standing in for
the app's own first-boot schema creation -- so the `--import-from` tests
can exercise the real ops/secrets_copy.py path against actual files, not a
mock.

No test here touches a real container runtime, a real socket bind (see
ops/ports.py -- `port_free` isn't injectable through create_instance, so
these tests rely on high, almost-certainly-free port numbers never
colliding with whatever's actually listening on the test machine), or the
real per-user registry (XDG_CONFIG_HOME is redirected to a tmp_path, same
as test_registry.py).
"""
import io
import json
import shutil
import sqlite3
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from job_squire_cli.ops import compose, lifecycle as lc, paths
from job_squire_cli.ops import registry as reg
from job_squire_cli.query import config as query_config_module

from tests.test_secrets_copy import (
    _SCHEMA,
    _apply_like_container_cli,
    _dump_like_container_cli,
    _seed_dest_defaults,
    _seed_source,
)


@pytest.fixture(autouse=True)
def force_linux_config_dir(monkeypatch):
    monkeypatch.setattr(query_config_module.platform, "system", lambda: "Linux")


@pytest.fixture(autouse=True)
def tmp_registry(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    return tmp_path / "job-squire" / reg.REGISTRY_FILENAME


@pytest.fixture
def data_root(tmp_path):
    return tmp_path / "instances"


def which_map(present):
    return lambda name: present.get(name)


class FakeRuntime:
    """See module docstring. `fail_projects` marks compose projects whose
    container "exits" immediately after up/start/restart with a FATAL log
    line, simulating app/deploy.py's startup guard refusing to boot."""

    def __init__(self):
        self.containers: dict[str, dict] = {}
        self.logs: dict[str, str] = {}
        self.fail_projects: set[str] = set()
        self.fail_pulls: set[str] = set()
        self.fail_stops: set[str] = set()
        self.fail_rmi: set[str] = set()
        self.fail_volume_rm: set[str] = set()
        self.removed_images: list[str] = []
        # Projects that should report Health.Status "starting" for this many
        # `inspect` polls before flipping to "healthy" -- lets a test drive
        # wait_for_state through several "starting" observations the same
        # way a real container's start_period does, instead of ops/
        # lifecycle.py ever seeing "healthy" on the very first poll.
        self.health_delay: dict[str, int] = {}
        # Projects that should come up already Health.Status "unhealthy"
        # (as if the runtime's own healthcheck already exhausted its
        # retries) -- lets a test exercise `_raise_for_failed_state`'s
        # unhealthy branch distinctly from a genuinely exited container.
        self.unhealthy_projects: set[str] = set()
        # Stand-in for the real `{container_name}-data` named volume every
        # compose "up"/"create" implicitly materializes (ops/compose.py's
        # `data_volume_key`) -- container_name == project throughout this
        # test module, so `f"{project}-data"` is the same literal name
        # ops/lifecycle.py's leftover-volume check/cleanup would compute.
        self.volumes: set[str] = set()
        self.calls: list[tuple] = []
        # Stand-in for "what the named volume contains", keyed by container
        # name -- populated whenever a compose call supplies `cwd` (create/
        # up/start/restart all pass `cwd=root`; there's no `--project-
        # directory` in the real argv -- see ops/compose.py's
        # `_compose_argv` docstring).
        self.data_dirs: dict[str, Path] = {}

    def run(self, args, **kwargs):
        args = list(args)
        self.calls.append(tuple(args))

        if args[:2] in (["docker", "info"], ["podman", "info"]):
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        if len(args) == 3 and args[1] == "pull":
            image = args[2]
            if image in self.fail_pulls:
                return SimpleNamespace(returncode=1, stdout="", stderr=f"error pulling {image}")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        if args[0] == "cosign" and args[1] == "verify":
            # compose.pull_image() (SEC-09) runs this against every image
            # right after a successful pull. Always "verified" here --
            # tests/test_compose.py is where cosign-failure behavior itself
            # is exercised; these lifecycle tests are about pull/stop/swap
            # ordering, not signature verification.
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        if len(args) == 3 and args[1] == "rmi":
            image = args[2]
            if image in self.fail_rmi:
                return SimpleNamespace(returncode=1, stdout="", stderr=f"error removing {image}")
            self.removed_images.append(image)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        if len(args) >= 2 and args[1] == "volume":
            if args[2] == "ls":
                # [runtime, "volume", "ls", "--format", "{{.Name}}", "--filter", "name=<substring>"]
                substring = args[args.index("--filter") + 1].split("=", 1)[1]
                matches = "\n".join(sorted(v for v in self.volumes if substring in v))
                return SimpleNamespace(returncode=0, stdout=matches, stderr="")
            if args[2] == "rm":
                volume_name = args[3]
                if volume_name in self.fail_volume_rm:
                    return SimpleNamespace(returncode=1, stdout="", stderr=f"error removing {volume_name}")
                if volume_name in self.volumes:
                    self.volumes.discard(volume_name)
                    return SimpleNamespace(returncode=0, stdout="", stderr="")
                return SimpleNamespace(returncode=1, stdout="", stderr=f"no such volume: {volume_name}")

        if len(args) >= 2 and args[1] == "compose":
            project = args[args.index("-p") + 1]
            cwd = kwargs.get("cwd")
            if "up" in args and "-d" in args:
                self._on_up(project, cwd)
            elif args[-1] == "create":
                self._on_create(project, cwd)
            elif args[-1] == "stop":
                if project in self.fail_stops:
                    return SimpleNamespace(returncode=1, stdout="", stderr=f"error stopping {project}")
                self._on_stop(project)
            elif args[-1] in ("start", "restart"):
                self._on_up(project, cwd)
            elif "down" in args:
                self.containers.pop(project, None)
                if "-v" in args:
                    self.volumes.discard(f"{project}-data")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        if len(args) >= 2 and args[1] == "inspect":
            container_name = args[-1]
            state = self.containers.get(container_name)
            if state is None:
                return SimpleNamespace(returncode=1, stdout="", stderr="no such container")
            remaining = self.health_delay.get(container_name, 0)
            if remaining > 0:
                remaining -= 1
                self.health_delay[container_name] = remaining
                if remaining == 0:
                    state["Health"] = {"Status": "healthy"}
            return SimpleNamespace(returncode=0, stdout=json.dumps(state), stderr="")

        if len(args) >= 2 and args[1] == "logs":
            return SimpleNamespace(returncode=0, stdout="", stderr=self.logs.get(args[-1], ""))

        if len(args) >= 4 and args[1] == "exec":
            # [runtime, "exec", "-T"|"-i", container_name, "python3", "-m", "app.<whatever>_cli"]
            container_name = args[3] if args[2] in ("-T", "-i") else args[2]
            module = args[-1]
            state = self.containers.get(container_name)
            if state is None or state.get("Status") != "running":
                return SimpleNamespace(
                    returncode=1, stdout=b"", stderr=b"container not running -- cannot exec"
                )
            if module == "app.backup_cli":
                return SimpleNamespace(
                    returncode=0, stdout=self._fake_volume_snapshot(container_name), stderr=b"",
                )
            if module == "app.secrets_copy_cli":
                # Fake dump/apply the same way test_secrets_copy.py's own
                # container_fake_run does, against this container's fake
                # volume contents (self.data_dirs).
                db_path = self.data_dirs[container_name] / paths.DB_FILENAME
                payload = json.loads(kwargs["input"])
                if payload["op"] == "dump":
                    response = _dump_like_container_cli(db_path, payload["tables"])
                else:
                    response = _apply_like_container_cli(db_path, payload["tables"])
                return SimpleNamespace(returncode=0, stdout=json.dumps(response), stderr="")
            raise AssertionError(f"unexpected exec module in test: {module}")

        if len(args) >= 4 and args[1] == "cp":
            # [runtime, "cp", "<staging_dir>/.", "<container_name>:/data"]
            src, dst = args[2], args[3]
            container_name, _, _dest_path = dst.partition(":")
            target = self.data_dirs.get(container_name)
            if target is None:
                return SimpleNamespace(returncode=1, stdout="", stderr=f"no such container: {container_name}")
            src_dir = Path(src[:-2]) if src.endswith("/.") else Path(src)
            target.mkdir(parents=True, exist_ok=True)
            if src_dir.exists():
                for path in sorted(src_dir.rglob("*")):
                    if path.is_dir():
                        continue
                    rel = path.relative_to(src_dir).as_posix()
                    dest = target / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(path, dest)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        raise AssertionError(f"unexpected call in test: {args}")

    def _fake_volume_snapshot(self, container_name: str) -> bytes:
        """Tar up whatever's in this container's fake data dir, minus
        `.env` -- the fake equivalent of app/backup_cli.py's
        `build_backup_archive(..., include_env=False)`."""
        data_dir = self.data_dirs.get(container_name)
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            if data_dir is not None and data_dir.exists():
                for path in sorted(data_dir.rglob("*")):
                    if path.is_dir():
                        continue
                    rel = path.relative_to(data_dir).as_posix()
                    if rel == paths.DATA_ENV_FILENAME:
                        continue
                    tar.add(path, arcname=rel)
        return buf.getvalue()

    def _on_create(self, project, cwd):
        if project not in self.containers:
            self.containers[project] = {"Status": "created"}
        self.volumes.add(f"{project}-data")
        if cwd is not None:
            self.data_dirs[project] = paths.data_dir(Path(cwd))

    def _on_up(self, project, cwd):
        self.volumes.add(f"{project}-data")
        if project in self.fail_projects:
            self.containers[project] = {"Status": "exited", "ExitCode": 1}
            self.logs[project] = (
                "INFO: booting\n"
                "FATAL: PUBLIC_URL='' is unsafe for DEPLOY_MODE='network': network mode "
                "assumes an external reverse proxy terminates TLS. Fix: set "
                "PUBLIC_URL=https://<your-domain>, or set DEPLOY_MODE=local.\n"
            )
            return
        if project in self.unhealthy_projects:
            self.containers[project] = {"Status": "running", "Health": {"Status": "unhealthy"}}
            return
        initial_health = "starting" if self.health_delay.get(project, 0) > 0 else "healthy"
        self.containers[project] = {"Status": "running", "Health": {"Status": initial_health}}
        if cwd is not None:
            self.data_dirs[project] = paths.data_dir(Path(cwd))
            db_path = paths.sqlite_db_path(Path(cwd))
            if not db_path.exists():
                db_path.parent.mkdir(parents=True, exist_ok=True)
                conn = sqlite3.connect(str(db_path))
                conn.executescript(_SCHEMA)
                _seed_dest_defaults(conn)
                conn.close()

    def _on_stop(self, project):
        state = self.containers.get(project)
        if state is not None:
            state["Status"] = "exited"
            state.pop("Health", None)


@pytest.fixture
def fake():
    return FakeRuntime()


def create_kwargs(fake, **overrides):
    kwargs = dict(
        run=fake.run, which=which_map({"docker": "/usr/bin/docker"}),
        sleep=lambda _s: None, confirm=lambda _msg: True,
    )
    kwargs.update(overrides)
    return kwargs


# ── create: local mode end to end ────────────────────────────────────────


def test_create_local_instance_end_to_end(fake, data_root):
    result = lc.create_instance(name="Castelo", mode="local", data_root=data_root, **create_kwargs(fake))

    inst = result.instance
    assert inst.name == "castelo"
    assert inst.mode == "local"
    assert inst.runtime == "docker"
    assert reg.get_instance("castelo") == inst  # registered
    assert result.health["Status"] == "running"
    assert result.health["Health"]["Status"] == "healthy"

    # Only localhost/127.0.0.1 links -- never a LAN IP.
    assert inst.public_url.startswith("http://localhost:")
    assert "127.0.0.1" in paths.compose_path(paths.instance_root("castelo", data_root)).read_text()

    # Admin credentials were generated and reported back for display.
    assert result.admin_password_generated is True
    assert len(result.admin_password) > 8


def test_create_second_local_instance_gets_distinct_ports_and_cookie_names(fake, data_root):
    first = lc.create_instance(name="one", mode="local", data_root=data_root, **create_kwargs(fake))
    second = lc.create_instance(name="two", mode="local", data_root=data_root, **create_kwargs(fake))

    assert first.instance.app_port != second.instance.app_port
    assert first.instance.mcp_port != second.instance.mcp_port
    assert first.instance.cookie_name != second.instance.cookie_name
    assert first.instance.cookie_name == "one_session"
    assert second.instance.cookie_name == "two_session"


def test_create_writes_session_cookie_name_explicitly_for_hyphenated_names(fake, data_root):
    result = lc.create_instance(name="job-hunt-2", mode="local", data_root=data_root, **create_kwargs(fake))
    data_env = paths.data_env_path(paths.instance_root("job-hunt-2", data_root)).read_text()
    assert "SESSION_COOKIE_NAME=job-hunt-2_session" in data_env
    assert result.instance.cookie_name == "job-hunt-2_session"


def test_create_never_prompts_for_runtime_install_when_one_already_works(fake, data_root):
    lc.create_instance(name="castelo", mode="local", data_root=data_root, **create_kwargs(fake))
    assert ("docker", "info") in fake.calls
    assert not any("brew" in call or "apt-get" in call for call in fake.calls)


# ── create: waiting through "starting" before healthy/unhealthy ─────────


def test_create_waits_through_several_starting_polls_before_healthy(fake, data_root):
    """Reproduces the reported race: a container that reports Health.Status
    "starting" for several `inspect` polls (mirroring a real image's
    start_period) before flipping to "healthy" must not make create_instance
    raise -- wait_for_state should just keep polling through "starting"."""
    fake.health_delay["job-squire-castelo"] = 4

    result = lc.create_instance(name="castelo", mode="local", data_root=data_root, **create_kwargs(fake))

    assert result.health["Health"]["Status"] == "healthy"
    inspect_calls = [c for c in fake.calls if len(c) >= 2 and c[1] == "inspect" and c[-1] == "job-squire-castelo"]
    # 3 "starting" observations, then the 4th poll that first sees "healthy" --
    # if wait_for_state raised on the first "starting" poll instead of
    # continuing to wait, this would be 1.
    assert len(inspect_calls) == 4


def test_create_raises_for_unhealthy_container_not_merely_starting(fake, data_root):
    """A container the runtime itself has already marked "unhealthy" (its
    own healthcheck exhausted its retries) is a genuine failure -- distinct
    from "starting", which is not."""
    fake.unhealthy_projects.add("job-squire-castelo")

    with pytest.raises(lc.LifecycleError, match="unhealthy"):
        lc.create_instance(name="castelo", mode="local", data_root=data_root, **create_kwargs(fake))

    # Registered anyway, same as an exited container -- status/remove need
    # to be able to see and clean up a failed create.
    assert reg.get_instance("castelo") is not None


# ── create: leftover volume from a same-named, data-kept removal ────────


def test_create_detects_leftover_volume_and_removes_it_when_confirmed(fake, data_root):
    lc.create_instance(name="castelo", mode="local", data_root=data_root, **create_kwargs(fake))
    lc.remove_instance("castelo", data_root=data_root, run=fake.run, keep_data=True)
    assert reg.get_instance("castelo") is None
    assert "job-squire-castelo-data" in fake.volumes  # left behind on purpose by keep_data=True

    prompts = []

    def confirm(msg):
        prompts.append(msg)
        return True

    result = lc.create_instance(
        name="castelo", mode="local", data_root=data_root, **create_kwargs(fake, confirm=confirm),
    )

    assert any("leftover" in p.lower() and "castelo" in p for p in prompts)
    assert reg.get_instance("castelo") == result.instance
    # The old volume was removed before the new instance stood its own back up.
    assert "job-squire-castelo-data" in fake.volumes  # recreated fresh by this second create's own up


def test_create_leftover_volume_declined_raises_and_registers_nothing(fake, data_root):
    lc.create_instance(name="castelo", mode="local", data_root=data_root, **create_kwargs(fake))
    lc.remove_instance("castelo", data_root=data_root, run=fake.run, keep_data=True)
    assert "job-squire-castelo-data" in fake.volumes

    with pytest.raises(lc.LeftoverVolumeError, match="castelo"):
        lc.create_instance(
            name="castelo", mode="local", data_root=data_root, **create_kwargs(fake, confirm=lambda _msg: False),
        )

    assert reg.get_instance("castelo") is None
    assert "job-squire-castelo-data" in fake.volumes  # declined -- left exactly as it was


def test_create_with_no_leftover_volume_never_prompts_about_one(fake, data_root):
    def exploding_confirm(msg):
        raise AssertionError(f"should never be asked about a volume that doesn't exist: {msg}")

    lc.create_instance(name="castelo", mode="local", data_root=data_root, **create_kwargs(fake, confirm=exploding_confirm))
    assert reg.get_instance("castelo") is not None


# ── create: name collisions fail fast, before any side effects ──────────


def test_create_collision_raises_before_touching_runtime_or_disk(fake, data_root):
    lc.create_instance(name="castelo", mode="local", data_root=data_root, **create_kwargs(fake))
    calls_after_first = len(fake.calls)

    with pytest.raises(reg.NameCollisionError):
        lc.create_instance(name="Castelo", mode="local", data_root=data_root, **create_kwargs(fake))

    # No new runtime/compose calls were made for the rejected second create.
    assert len(fake.calls) == calls_after_first


# ── create: network mode and the startup guard ───────────────────────────


def test_create_network_mode_requires_hostname(fake, data_root):
    with pytest.raises(lc.LifecycleError, match="hostname"):
        lc.create_instance(name="castelo", mode="network", data_root=data_root, **create_kwargs(fake))


def test_create_surfaces_startup_guard_failure_verbatim(fake, data_root):
    fake.fail_projects.add("job-squire-castelo")

    with pytest.raises(lc.StartupGuardFailure) as excinfo:
        lc.create_instance(
            name="castelo", mode="network", hostname="squire.example.com",
            data_root=data_root, **create_kwargs(fake),
        )

    messages = excinfo.value.messages
    assert len(messages) == 1
    assert messages[0].startswith("FATAL:")
    assert "PUBLIC_URL" in messages[0]
    assert "Fix:" in messages[0]

    # The instance is still registered even though it failed to come up --
    # `status`/`remove` need to be able to see and clean up a failed create.
    assert reg.get_instance("castelo") is not None


def test_create_network_mode_success_binds_all_interfaces_not_loopback(fake, data_root):
    result = lc.create_instance(
        name="castelo", mode="network", hostname="squire.example.com",
        data_root=data_root, **create_kwargs(fake),
    )
    compose_yaml = paths.compose_path(paths.instance_root("castelo", data_root)).read_text()
    assert "0.0.0.0:" in compose_yaml
    assert result.instance.public_url == "https://squire.example.com"


# ── start / stop / restart ───────────────────────────────────────────────


def test_start_stop_restart_roundtrip(fake, data_root):
    lc.create_instance(name="castelo", mode="local", data_root=data_root, **create_kwargs(fake))

    lc.stop_instance("castelo", data_root=data_root, run=fake.run)
    assert fake.containers["job-squire-castelo"]["Status"] == "exited"

    state = lc.start_instance("castelo", data_root=data_root, run=fake.run, sleep=lambda _s: None)
    assert state["Status"] == "running"

    state = lc.restart_instance("castelo", data_root=data_root, run=fake.run, sleep=lambda _s: None)
    assert state["Status"] == "running"


def test_start_unregistered_instance_raises_not_found(fake, data_root):
    with pytest.raises(lc.InstanceNotFoundError):
        lc.start_instance("ghost", data_root=data_root, run=fake.run)


def test_start_surfaces_guard_failure(fake, data_root):
    lc.create_instance(name="castelo", mode="local", data_root=data_root, **create_kwargs(fake))
    lc.stop_instance("castelo", data_root=data_root, run=fake.run)
    fake.fail_projects.add("job-squire-castelo")

    with pytest.raises(lc.StartupGuardFailure):
        lc.start_instance("castelo", data_root=data_root, run=fake.run, sleep=lambda _s: None)


# ── remove: keep-or-delete-data prompt ───────────────────────────────────


def test_remove_deletes_data_when_confirmed(fake, data_root):
    lc.create_instance(name="castelo", mode="local", data_root=data_root, **create_kwargs(fake))
    root = paths.instance_root("castelo", data_root)
    assert root.exists()

    result = lc.remove_instance(
        "castelo", data_root=data_root, run=fake.run, confirm_delete=lambda _msg: True,
    )
    assert result.data_kept is False
    assert not root.exists()
    assert reg.get_instance("castelo") is None
    assert "job-squire-castelo" not in fake.containers


def test_remove_keeps_data_when_declined(fake, data_root):
    lc.create_instance(name="castelo", mode="local", data_root=data_root, **create_kwargs(fake))
    root = paths.instance_root("castelo", data_root)

    result = lc.remove_instance(
        "castelo", data_root=data_root, run=fake.run, confirm_delete=lambda _msg: False,
    )
    assert result.data_kept is True
    assert root.exists()
    assert reg.get_instance("castelo") is None


def test_remove_defaults_to_keeping_data_when_nothing_asks(fake, data_root):
    """No confirm_delete and no explicit keep_data: the safe default wins --
    removing an instance should never silently destroy someone's
    job-search history."""
    lc.create_instance(name="castelo", mode="local", data_root=data_root, **create_kwargs(fake))
    root = paths.instance_root("castelo", data_root)

    result = lc.remove_instance("castelo", data_root=data_root, run=fake.run)
    assert result.data_kept is True
    assert root.exists()


def test_remove_explicit_keep_data_skips_the_prompt_entirely(fake, data_root):
    lc.create_instance(name="castelo", mode="local", data_root=data_root, **create_kwargs(fake))

    def exploding_confirm(_msg):
        raise AssertionError("should never be asked when keep_data is explicit")

    result = lc.remove_instance(
        "castelo", data_root=data_root, run=fake.run, keep_data=False, confirm_delete=exploding_confirm,
    )
    assert result.data_kept is False


def test_remove_instance_with_already_missing_root_skips_compose_down(fake, data_root):
    """A registry entry can outlive its root directory -- e.g. someone rm
    -rf'd a scratch/verify data_root, or a prior uninstall died partway
    through. subprocess.Popen raises FileNotFoundError outright when `cwd`
    doesn't exist, so there's nothing for `docker/podman compose down` to
    do; remove_instance must not call it, and must still clear the
    registry entry rather than blowing up (which would otherwise abort a
    multi-instance `uninstall_everything` loop partway through)."""
    lc.create_instance(name="castelo", mode="local", data_root=data_root, **create_kwargs(fake))
    root = paths.instance_root("castelo", data_root)
    shutil.rmtree(root)
    assert not root.exists()

    result = lc.remove_instance("castelo", data_root=data_root, run=fake.run, keep_data=True)

    assert result.data_kept is True
    assert reg.get_instance("castelo") is None
    assert not any(call[-1] == "down" for call in fake.calls)


# ── remove: MCP query config cleanup (DEAD-05, 2026-09-08 audit) ─────────


def test_remove_instance_clears_its_query_config_entry(fake, data_root):
    """query/config.py's mcp.json is keyed by instance name with no
    lifecycle tie to the registry, so nothing else cleared it -- removing an
    instance used to leave an orphaned endpoint/token behind for a name that
    no longer resolves to anything. remove_instance must drop it too."""
    lc.create_instance(name="castelo", mode="local", data_root=data_root, **create_kwargs(fake))
    query_config_module.set_instance("castelo", endpoint="http://localhost:9000", token="jsq_mcp_xyz")
    assert "castelo" in query_config_module.load_raw_config()["instances"]

    result = lc.remove_instance("castelo", data_root=data_root, run=fake.run, keep_data=True)

    assert result.query_config_cleared is True
    assert "castelo" not in query_config_module.load_raw_config()["instances"]


def test_remove_instance_with_no_query_config_entry_is_a_clean_no_op(fake, data_root):
    """The common case -- `configure --mcp-token`/`--endpoint` was never run
    for this instance -- must not report a clear that didn't happen, and
    must not raise just because there was nothing to remove."""
    lc.create_instance(name="castelo", mode="local", data_root=data_root, **create_kwargs(fake))
    assert query_config_module.load_raw_config()["instances"] == {}

    result = lc.remove_instance("castelo", data_root=data_root, run=fake.run, keep_data=True)

    assert result.query_config_cleared is False


def test_remove_instance_clears_only_the_removed_instances_query_entry(fake, data_root):
    """A second instance's endpoint/token, and the default pointer, must
    survive removing a different instance."""
    lc.create_instance(name="castelo", mode="local", data_root=data_root, **create_kwargs(fake))
    lc.create_instance(name="segundo", mode="local", data_root=data_root, **create_kwargs(fake))
    query_config_module.set_instance("castelo", endpoint="http://localhost:9000", token="t1")
    query_config_module.set_instance("segundo", endpoint="http://localhost:9001", token="t2",
                                      make_default=False)

    result = lc.remove_instance("castelo", data_root=data_root, run=fake.run, keep_data=True)

    assert result.query_config_cleared is True
    data = query_config_module.load_raw_config()
    assert "castelo" not in data["instances"]
    assert data["instances"]["segundo"]["token"] == "t2"
    assert data["default"] == "segundo"


# ── remove: the named data volume follows keep_data, not just the host dir ──


def test_remove_deletes_data_also_removes_the_named_volume(fake, data_root):
    lc.create_instance(name="castelo", mode="local", data_root=data_root, **create_kwargs(fake))
    assert "job-squire-castelo-data" in fake.volumes

    result = lc.remove_instance(
        "castelo", data_root=data_root, run=fake.run, confirm_delete=lambda _msg: True,
    )
    assert result.data_kept is False
    assert result.volumes_removed == ["job-squire-castelo-data"]
    assert "job-squire-castelo-data" not in fake.volumes


def test_remove_keeps_data_leaves_the_named_volume_alone(fake, data_root):
    lc.create_instance(name="castelo", mode="local", data_root=data_root, **create_kwargs(fake))

    result = lc.remove_instance(
        "castelo", data_root=data_root, run=fake.run, confirm_delete=lambda _msg: False,
    )
    assert result.data_kept is True
    assert result.volumes_removed == []
    assert "job-squire-castelo-data" in fake.volumes


def test_remove_with_missing_root_still_sweeps_for_a_leftover_volume(fake, data_root):
    """The volume is a separate Docker-daemon-managed resource from the host
    `root` directory -- if `root` was already deleted out from under the
    registry (see test_remove_instance_with_already_missing_root_skips_
    compose_down), `compose down -v` never runs (no compose file to point
    it at), but the volume can still be found and removed directly."""
    lc.create_instance(name="castelo", mode="local", data_root=data_root, **create_kwargs(fake))
    root = paths.instance_root("castelo", data_root)
    shutil.rmtree(root)
    assert "job-squire-castelo-data" in fake.volumes

    result = lc.remove_instance("castelo", data_root=data_root, run=fake.run, keep_data=False)

    assert result.volumes_removed == ["job-squire-castelo-data"]
    assert "job-squire-castelo-data" not in fake.volumes


# ── remove: --remove-image (opt-in image cleanup) ────────────────────────


def test_remove_leaves_image_alone_by_default(fake, data_root):
    """The bug this guards against: `compose down` never removes the
    image, and until `remove_image=True` is passed explicitly, job-squire
    must never call `rmi` either -- the image stays exactly as `compose
    down` alone would leave it."""
    lc.create_instance(name="castelo", mode="local", data_root=data_root, **create_kwargs(fake))

    result = lc.remove_instance("castelo", data_root=data_root, run=fake.run, keep_data=True)

    assert result.image_removed is False
    assert result.image_kept_reason is None
    assert fake.removed_images == []
    assert not any(call[1] == "rmi" for call in fake.calls if len(call) > 1)


def test_remove_image_removes_an_unshared_image(fake, data_root):
    lc.create_instance(name="castelo", mode="local", data_root=data_root, **create_kwargs(fake))

    result = lc.remove_instance(
        "castelo", data_root=data_root, run=fake.run, keep_data=True, remove_image=True,
    )

    assert result.image_removed is True
    assert result.image == "ghcr.io/dellipse/job-squire:latest"
    assert result.image_kept_reason is None
    assert fake.removed_images == ["ghcr.io/dellipse/job-squire:latest"]


def test_remove_image_keeps_an_image_still_used_by_another_instance(fake, data_root):
    """Two instances created from the same default image (the common
    case): removing one must not `rmi` the tag the other is still
    running."""
    lc.create_instance(name="one", mode="local", data_root=data_root, **create_kwargs(fake))
    lc.create_instance(name="two", mode="local", data_root=data_root, **create_kwargs(fake))

    result = lc.remove_instance(
        "one", data_root=data_root, run=fake.run, keep_data=True, remove_image=True,
    )

    assert result.image_removed is False
    assert result.image_kept_reason == "still used by another registered instance"
    assert fake.removed_images == []
    # "two" is still registered and untouched.
    assert reg.get_instance("two") is not None


def test_remove_image_removes_the_last_instance_sharing_it(fake, data_root):
    """Once every other instance sharing the image is gone, removing the
    final one does trigger `rmi`."""
    lc.create_instance(name="one", mode="local", data_root=data_root, **create_kwargs(fake))
    lc.create_instance(name="two", mode="local", data_root=data_root, **create_kwargs(fake))

    lc.remove_instance("one", data_root=data_root, run=fake.run, keep_data=True, remove_image=True)
    result = lc.remove_instance("two", data_root=data_root, run=fake.run, keep_data=True, remove_image=True)

    assert result.image_removed is True
    assert fake.removed_images == ["ghcr.io/dellipse/job-squire:latest"]


def test_remove_image_reports_rmi_failure_without_raising(fake, data_root):
    lc.create_instance(name="castelo", mode="local", data_root=data_root, **create_kwargs(fake))
    fake.fail_rmi.add("ghcr.io/dellipse/job-squire:latest")

    result = lc.remove_instance(
        "castelo", data_root=data_root, run=fake.run, keep_data=True, remove_image=True,
    )

    assert result.image_removed is False
    assert "error removing" in result.image_kept_reason
    # Removal of the instance itself still succeeded.
    assert reg.get_instance("castelo") is None


def test_remove_image_skipped_when_root_already_missing(fake, data_root):
    """Mirrors test_remove_instance_with_already_missing_root_skips_compose_down:
    with no compose file to read, there's no image to remove either --
    remove_instance must not raise trying to find one."""
    lc.create_instance(name="castelo", mode="local", data_root=data_root, **create_kwargs(fake))
    root = paths.instance_root("castelo", data_root)
    shutil.rmtree(root)

    result = lc.remove_instance(
        "castelo", data_root=data_root, run=fake.run, keep_data=True, remove_image=True,
    )

    assert result.image is None
    assert result.image_removed is False
    assert "couldn't determine" in result.image_kept_reason
    assert fake.removed_images == []


# ── status / list: health and drift ──────────────────────────────────────


def test_status_for_healthy_instance(fake, data_root):
    lc.create_instance(name="castelo", mode="local", data_root=data_root, **create_kwargs(fake))
    status = lc.status_for(reg.get_instance("castelo"), run=fake.run)
    assert status.health == "healthy"
    assert status.observed.container_running is True
    assert status.drift == []


def test_status_reports_drift_when_container_missing_outside_the_cli(fake, data_root):
    lc.create_instance(name="castelo", mode="local", data_root=data_root, **create_kwargs(fake))
    # Simulate the container having been removed by a direct `docker rm`
    # outside the CLI.
    del fake.containers["job-squire-castelo"]

    status = lc.status_for(reg.get_instance("castelo"), run=fake.run)
    assert status.health == "not created"
    assert status.observed.container_running is False
    assert any(d.field == "container" for d in status.drift)


def test_list_status_covers_every_registered_instance(fake, data_root):
    lc.create_instance(name="one", mode="local", data_root=data_root, **create_kwargs(fake))
    lc.create_instance(name="two", mode="local", data_root=data_root, **create_kwargs(fake))
    statuses = lc.list_status(run=fake.run)
    assert {s.instance.name for s in statuses} == {"one", "two"}


# ── create --import-from ──────────────────────────────────────────────────


def test_create_import_from_copies_schedule_env_and_db_settings(fake, data_root):
    lc.create_instance(name="source", mode="local", data_root=data_root, **create_kwargs(fake))
    source_root = paths.instance_root("source", data_root)

    # Seed the source instance's schedule vars (as if set by hand/settings)
    # and its database (as the real app would have it after use).
    with paths.data_env_path(source_root).open("a") as fh:
        fh.write("\nSCHEDULE_TZ=America/Chicago\nSCHEDULE_WEEKDAY_HOURS=8,13,17\n")
    source_secret_key = lc.secrets_copy.read_secret_key(source_root)
    conn = sqlite3.connect(str(paths.sqlite_db_path(source_root)))
    conn.executescript("DELETE FROM search_config; DELETE FROM smtp_config; DELETE FROM ai_config; "
                        "DELETE FROM users;")
    _seed_source(conn, source_secret_key)
    conn.close()

    dest_result = lc.create_instance(
        name="dest", mode="local", data_root=data_root, import_from="source",
        **create_kwargs(fake),
    )

    dest_root = paths.instance_root("dest", data_root)
    dest_env = paths.data_env_path(dest_root).read_text()
    assert "SCHEDULE_TZ=America/Chicago" in dest_env
    assert "SCHEDULE_WEEKDAY_HOURS=8,13,17" in dest_env

    dconn = sqlite3.connect(str(paths.sqlite_db_path(dest_root)))
    dconn.row_factory = sqlite3.Row
    search = dconn.execute("SELECT * FROM search_config WHERE id = 1").fetchone()
    assert search["titles"] == "Engineer"
    assert search["location"] == "Austin, TX"
    dconn.close()

    assert dest_result.import_summary is not None
    assert "search_config" in dest_result.import_summary.tables_copied
    assert dest_result.import_summary.secrets_copied is False

    # The copy runs via docker/podman exec against both instances' already-
    # running containers now (CLI-01/TEST-03) -- no more stop/restart
    # bracket around it, so the destination just stays running throughout.
    assert fake.containers["job-squire-dest"]["Status"] == "running"


def test_create_import_from_unknown_instance_raises(fake, data_root):
    with pytest.raises(lc.NoImportSourceError):
        lc.create_instance(
            name="dest", mode="local", data_root=data_root, import_from="nonexistent",
            **create_kwargs(fake),
        )


# ── update / rollback ──────────────────────────────────────────────────


def test_update_pulls_stops_swaps_and_recreates_in_order(fake, data_root):
    lc.create_instance(name="castelo", mode="local", data_root=data_root, **create_kwargs(fake))
    root = paths.instance_root("castelo", data_root)
    assert compose.read_image(root) == compose.DEFAULT_IMAGE

    result = lc.update_instance(
        "castelo", version="0.7.0", data_root=data_root, run=fake.run, sleep=lambda _s: None,
    )

    assert result.previous_image == compose.DEFAULT_IMAGE
    assert result.new_image == "ghcr.io/dellipse/job-squire:0.7.0"
    assert compose.read_image(root) == "ghcr.io/dellipse/job-squire:0.7.0"
    assert result.health["Status"] == "running"

    # Order: pull, then stop, then up --force-recreate.
    kinds = []
    for call in fake.calls:
        if call[1] == "pull":
            kinds.append("pull")
        elif call[1] == "compose" and call[-1] == "stop":
            kinds.append("stop")
        elif call[1] == "compose" and "up" in call and "-d" in call:
            kinds.append("up")
    first_pull = kinds.index("pull")
    first_stop = kinds.index("stop")
    last_up = len(kinds) - 1 - kinds[::-1].index("up")
    assert first_pull < first_stop < last_up


def test_update_records_previous_image_in_compose_env(fake, data_root):
    lc.create_instance(name="castelo", mode="local", data_root=data_root, **create_kwargs(fake))
    root = paths.instance_root("castelo", data_root)

    lc.update_instance("castelo", version="0.7.0", data_root=data_root, run=fake.run, sleep=lambda _s: None)
    assert compose.read_compose_env_value(root, "PREVIOUS_IMAGE") == compose.DEFAULT_IMAGE


def test_update_defaults_to_latest(fake, data_root):
    lc.create_instance(name="castelo", mode="local", data_root=data_root, **create_kwargs(fake))
    root = paths.instance_root("castelo", data_root)
    compose.write_image(root, "ghcr.io/dellipse/job-squire:0.6.0")

    result = lc.update_instance("castelo", data_root=data_root, run=fake.run, sleep=lambda _s: None)
    assert result.new_image == "ghcr.io/dellipse/job-squire:latest"


def test_update_failed_pull_never_touches_the_running_container(fake, data_root):
    """The core WAL-safety guarantee: if the pull fails, the container is
    never stopped and the compose file's image line never changes."""
    lc.create_instance(name="castelo", mode="local", data_root=data_root, **create_kwargs(fake))
    root = paths.instance_root("castelo", data_root)
    fake.fail_pulls.add("ghcr.io/dellipse/job-squire:0.7.0")

    with pytest.raises(lc.LifecycleError, match="Failed to pull"):
        lc.update_instance("castelo", version="0.7.0", data_root=data_root, run=fake.run, sleep=lambda _s: None)

    assert fake.containers["job-squire-castelo"]["Status"] == "running"
    assert compose.read_image(root) == compose.DEFAULT_IMAGE
    assert compose.read_compose_env_value(root, "PREVIOUS_IMAGE") is None
    assert not any(call[1] == "compose" and call[-1] == "stop" for call in fake.calls)


def test_update_failed_stop_leaves_image_unswapped(fake, data_root):
    lc.create_instance(name="castelo", mode="local", data_root=data_root, **create_kwargs(fake))
    root = paths.instance_root("castelo", data_root)
    fake.fail_stops.add("job-squire-castelo")

    with pytest.raises(lc.LifecycleError, match="Failed to stop"):
        lc.update_instance("castelo", version="0.7.0", data_root=data_root, run=fake.run, sleep=lambda _s: None)

    assert compose.read_image(root) == compose.DEFAULT_IMAGE
    assert compose.read_compose_env_value(root, "PREVIOUS_IMAGE") is None


def test_update_surfaces_startup_guard_failure_on_the_new_image(fake, data_root):
    lc.create_instance(name="castelo", mode="local", data_root=data_root, **create_kwargs(fake))
    fake.fail_projects.add("job-squire-castelo")

    with pytest.raises(lc.StartupGuardFailure):
        lc.update_instance("castelo", version="0.7.0", data_root=data_root, run=fake.run, sleep=lambda _s: None)


def test_update_unregistered_instance_raises_not_found(fake, data_root):
    with pytest.raises(lc.InstanceNotFoundError):
        lc.update_instance("ghost", data_root=data_root, run=fake.run)


def test_rollback_returns_to_the_previous_image(fake, data_root):
    lc.create_instance(name="castelo", mode="local", data_root=data_root, **create_kwargs(fake))
    root = paths.instance_root("castelo", data_root)

    lc.update_instance("castelo", version="0.7.0", data_root=data_root, run=fake.run, sleep=lambda _s: None)
    result = lc.rollback_instance("castelo", data_root=data_root, run=fake.run, sleep=lambda _s: None)

    assert result.new_image == compose.DEFAULT_IMAGE
    assert compose.read_image(root) == compose.DEFAULT_IMAGE
    # A second rollback swaps forward again -- no data lost either direction.
    result2 = lc.rollback_instance("castelo", data_root=data_root, run=fake.run, sleep=lambda _s: None)
    assert result2.new_image == "ghcr.io/dellipse/job-squire:0.7.0"


def test_rollback_without_a_prior_update_raises(fake, data_root):
    lc.create_instance(name="castelo", mode="local", data_root=data_root, **create_kwargs(fake))
    with pytest.raises(lc.LifecycleError, match="nothing to roll back"):
        lc.rollback_instance("castelo", data_root=data_root, run=fake.run, sleep=lambda _s: None)
