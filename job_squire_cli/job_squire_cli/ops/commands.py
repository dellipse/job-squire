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
"""Deployment/lifecycle command grammar.

The full grammar shipped up front with every command as a structural
stub, and each landed for real incrementally: `create`, `start`, `stop`,
`restart`, `status`, `list`, and `remove` wired to ops/lifecycle.py; MCP
authentication (`configure`) wired to ops/mcp_token.py; version movement
(`update`) wired to version-swap logic in ops/compose.py; and
passphrase-encrypted backup and restore (this file) wired to
ops/backup.py. (An `adopt` command for migrating an existing
three-container install onto the single-container image also shipped
along the way; removed 2026-07-17 once no installs remained on the old
topology to migrate.) Every real command here is a thin click
adapter: it does the interactive prompting and prints results, and
delegates every actual decision to ops/lifecycle.py (or, for `configure`,
ops/mcp_token.py and query/config.py; for `backup`/`restore`,
ops/backup.py), which take no click objects and are directly
unit-testable on their own.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import NoReturn
from urllib.parse import urlparse

import click

from . import backup, compose, lifecycle, mcp_token, secrets_copy
from . import self_update
from . import dns as dns_ops
from . import ollama_assist
from . import proxy as proxy_ops
from . import tailscale as tailscale_ops
from . import uninstall as uninstall_ops
from .compose import DEFAULT_IMAGE
from .registry import (
    Instance,
    InvalidNameError,
    NameCollisionError,
    RegistryError,
    derive_compose_project,
    get_instance,
    list_instances,
    sanitize_slug,
)
from ..query import config as query_config


# ── Shared error handling ────────────────────────────────────────────────


def _fail(message: str) -> NoReturn:
    click.echo(message, err=True)
    raise SystemExit(1)


def _handle_lifecycle_error(exc: lifecycle.LifecycleError) -> NoReturn:
    if isinstance(exc, lifecycle.StartupGuardFailure):
        # Reprint the app's own FATAL reason/fix verbatim, rather than a
        # generic "container exited".
        for line in exc.messages:
            click.echo(line, err=True)
        if not exc.messages:
            click.echo(str(exc), err=True)
    else:
        click.echo(str(exc), err=True)
    raise SystemExit(1)


# ── Input validation (SEC-08) ────────────────────────────────────────────
# `sanitize_slug` (ops/registry.py) is the good example these follow:
# reject early, at the click command body, with a clear message -- before
# anything is prompted, derived, or written to disk. Applied to every
# free-text CLI value that later gets f-string-interpolated (no quoting or
# escaping of its own) into a generated file: `data/.env`
# (ops/compose.py's `render_data_env`), a proxy nginx conf's comment lines
# (ops/proxy.py's render_web_conf), or the CLI-installed SWAG's compose
# YAML / Cloudflare DNS-01 credentials INI (ops/proxy.py's
# render_swag_compose, ops/dns.py's _write_cloudflare_credentials).

_CONTROL_CHARS_RE = re.compile(r"[\r\n\x00]")


def _reject_control_chars(value: str, flag: str) -> str:
    """Raise a clean CLI error if `value` contains a carriage return, line
    feed, or NUL byte -- any of which would let it smuggle extra lines into
    a file this CLI writes as plain, unquoted KEY=VALUE or comment text
    (e.g. a password containing a newline injecting an extra `data/.env`
    line such as `ALLOW_INSECURE=1`). A legitimate value never needs any of
    these three bytes, so nothing real gets rejected.
    """
    if _CONTROL_CHARS_RE.search(value):
        _fail(f"{flag} cannot contain a newline, carriage return, or NUL byte.")
    return value


# SEC-11 (2026-09-08 audit): --admin-password/--passphrase/--token accept
# the secret directly as a CLI flag value -- visible for the life of the
# process to anyone who can run `ps`, and left behind forever in shell
# history once typed. The interactive hidden-input prompt stays the
# default; a *-file flag or an env var are the scripted-use escape hatches
# that keep the secret off argv entirely.
def _resolve_secret(
    value: str | None, value_file: Path | None, env_var: str, *,
    prompt_label: str | None, confirm: bool = False,
) -> str | None:
    """Resolve a secret in priority order: explicit --flag value, --flag-file
    (first line, trailing newline stripped), the named environment
    variable, then an interactive hidden-input prompt (Click's default).

    prompt_label=None skips the prompt entirely and returns None when
    nothing else resolved -- for a caller like `create` where an omitted
    --admin-password means "auto-generate one", not "ask interactively".
    """
    if value is not None:
        return value
    if value_file is not None:
        try:
            raw = value_file.read_text(encoding="utf-8")
        except OSError as exc:
            _fail(f"Could not read {value_file}: {exc}")
        return raw.splitlines()[0] if raw.splitlines() else ""
    env_val = os.environ.get(env_var)
    if env_val:
        return env_val
    if prompt_label is None:
        return None
    return click.prompt(prompt_label, hide_input=True, confirmation_prompt=confirm)


_HOSTNAME_LABEL_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


def _validate_hostname(value: str, flag: str) -> str:
    """RFC-1123 hostname validation -- the same label rules DNS, SWAG, and
    nginx themselves enforce: each dot-separated label is 1-63 characters,
    letters/digits/hyphens only, never starting or ending with a hyphen;
    the whole name is at most 253 characters. Applied to every
    hostname-shaped value this CLI later templates into a generated nginx
    server block (ops/proxy.py's render_web_conf/render_mcp_conf, by way of
    derive_subdomains, which reads back exactly what `create` validated and
    wrote) or the SWAG compose file (render_swag_compose's URL) -- catching
    a bad one here, before it's ever written to disk, is what keeps it from
    breaking out of those templates.
    """
    candidate = value.strip().rstrip(".")
    if not candidate or len(candidate) > 253:
        _fail(f"{flag} {value!r} is not a valid hostname (1-253 characters).")
    for label in candidate.split("."):
        if not _HOSTNAME_LABEL_RE.match(label):
            _fail(
                f"{flag} {value!r} is not a valid hostname -- each label must be 1-63 characters "
                f"(letters, digits, hyphens only) and cannot start or end with a hyphen."
            )
    return value


_YAML_UNSAFE_RE = re.compile(r'["\\\r\n\x00]')


def _reject_yaml_unsafe(value: str, flag: str) -> str:
    """Reject a double quote, backslash, carriage return, line feed, or NUL
    byte -- the characters that would let `value` break out of the
    double-quoted YAML scalars `render_swag_compose` templates a DNS
    provider token into (a bare `"` ends the scalar early, letting
    arbitrary YAML follow the rest of `value`; an unescaped `\\` corrupts
    the scalar's own escaping) or smuggle an extra line into the unquoted
    INI value `ops/dns.py`'s `_write_cloudflare_credentials` writes for the
    same token. A real DuckDNS account token or Cloudflare API token is
    always a plain hex/base64url-ish string and never legitimately contains
    any of these, so this never rejects a real one.
    """
    if _YAML_UNSAFE_RE.search(value):
        _fail(f"{flag} cannot contain a double quote, backslash, newline, carriage return, or NUL byte.")
    return value


# ── create ────────────────────────────────────────────────────────────────


@click.command(help="Create a new local or network instance.")
@click.argument("name", required=False)
@click.option("--mode", type=click.Choice(lifecycle.VALID_MODES), default=None,
              help="local (loopback only) or network (behind a reverse proxy).")
@click.option("--hostname", default=None, help="Public hostname (required for --mode network).")
@click.option("--mcp-hostname", default=None, help="MCP hostname (network mode; defaults to mcp-<hostname>).")
@click.option("--import-from", default=None, help="Instance name to import basic settings from.")
@click.option("--copy-keys", is_flag=True, default=False,
              help="Also copy provider/SMTP/AI API keys from --import-from (decrypted and re-encrypted).")
@click.option("--admin-username", default="admin", show_default=True)
@click.option("--admin-password", default=None,
              help="Defaults to a freshly generated random password. Or use --admin-password-file / "
                   "JOB_SQUIRE_ADMIN_PASSWORD to set one without putting it on argv.")
@click.option("--admin-password-file", type=click.Path(exists=True, dir_okay=False, path_type=Path),
              default=None, help="Read the admin password from this file's first line.")
@click.option("--user-password", default="", help="Leave blank to create only the admin account.")
@click.option("--image", default=DEFAULT_IMAGE, show_default=True)
@click.option("--orbstack", "prefer_orbstack", is_flag=True, default=False,
              help="Prefer OrbStack over Podman if a runtime install is needed (macOS).")
@click.option("--docker-desktop", "prefer_docker_desktop", is_flag=True, default=False,
              help="Prefer Docker Desktop over Podman if a runtime install is needed (Windows).")
@click.option("--yes", "assume_yes", is_flag=True, default=False,
              help="Don't ask before installing a container runtime, configuring a reverse proxy, "
                   "or setting up Ollama.")
@click.option("--skip-ollama-check", is_flag=True, default=False,
              help="Don't check this machine's local-AI (Ollama) capability after the instance comes up.")
@click.option("--skip-proxy-setup", "skip_proxy_setup", is_flag=True, default=False,
              help="Don't offer to configure a reverse proxy after creating a network-mode instance.")
def create(name, mode, hostname, mcp_hostname, import_from, copy_keys, admin_username, admin_password,
           admin_password_file, user_password, image, prefer_orbstack, prefer_docker_desktop, assume_yes,
           skip_ollama_check, skip_proxy_setup):
    admin_password = _resolve_secret(
        admin_password, admin_password_file, "JOB_SQUIRE_ADMIN_PASSWORD", prompt_label=None,
    )

    # Validated before any prompting or disk I/O -- see the SEC-08 helpers
    # above. These are the free-text values that end up f-string-
    # interpolated into data/.env (ops/compose.py's render_data_env) with
    # no quoting of their own, so a newline here would otherwise smuggle in
    # an extra .env line.
    _reject_control_chars(admin_username, "--admin-username")
    if admin_password is not None:
        _reject_control_chars(admin_password, "--admin-password")
    _reject_control_chars(user_password, "--user-password")
    # SEC-08 follow-up (2026-09-08 audit): --image is templated unquoted into
    # docker-compose.yml's `image: {image}` line (ops/compose.py's
    # render_compose_yaml) -- same newline-smuggles-a-new-line shape as the
    # values above, just a different generated file.
    _reject_control_chars(image, "--image")

    if not name:
        name = click.prompt("Instance name")
    if not mode:
        mode = click.prompt("Deployment mode", type=click.Choice(lifecycle.VALID_MODES), default="local")
    if mode == "network" and not hostname:
        hostname = click.prompt("Public hostname (e.g. squire.example.com)")
    if hostname:
        hostname = _validate_hostname(hostname, "--hostname")
    if mcp_hostname:
        mcp_hostname = _validate_hostname(mcp_hostname, "--mcp-hostname")

    # Fail fast on a colliding name before asking anything else --
    # lifecycle.create_instance() would also catch this, but only after
    # the import-settings prompt below had already asked irrelevant
    # questions about an instance that's never going to be created.
    try:
        slug = sanitize_slug(name)
    except InvalidNameError as exc:
        _fail(str(exc))
    if get_instance(slug) is not None:
        _fail(f"An instance named {slug!r} is already registered.")

    if import_from is None:
        others = [i.name for i in list_instances()]
        if others and click.confirm(
            f"Import basic settings from an existing instance? ({', '.join(others)})", default=False
        ):
            import_from = click.prompt("Import from which instance", type=click.Choice(others))
            if not copy_keys:
                copy_keys = click.confirm(
                    "Also copy provider/SMTP/AI API keys? (off by default; decrypts with the source "
                    "instance's key and re-encrypts for the new one)", default=False,
                )

    confirm = (lambda _msg: True) if assume_yes else click.confirm

    try:
        result = lifecycle.create_instance(
            name=name, mode=mode, hostname=hostname, mcp_hostname=mcp_hostname,
            admin_username=admin_username, admin_password=admin_password, user_password=user_password,
            import_from=import_from, copy_keys=copy_keys, image=image, confirm=confirm,
            prefer_orbstack=prefer_orbstack, prefer_docker_desktop=prefer_docker_desktop,
        )
    except (NameCollisionError, InvalidNameError, RegistryError) as exc:
        _fail(str(exc))
    except lifecycle.LifecycleError as exc:
        _handle_lifecycle_error(exc)

    inst = result.instance
    click.echo(f"Instance {inst.name!r} created ({inst.mode} mode, runtime={inst.runtime}).")
    click.echo(f"  Web: {inst.public_url}")
    if inst.mode == "local":
        click.echo(f"  MCP: http://localhost:{inst.mcp_port}")
    else:
        click.echo(f"  MCP: https://{mcp_hostname or ('mcp-' + hostname)}")
    click.echo(f"  Admin login: {result.admin_username} / {result.admin_password}")
    if result.admin_password_generated:
        click.echo("  (password generated -- save it now, it will not be shown again)")
    if result.import_summary is not None:
        summary = result.import_summary
        if summary.tables_copied:
            click.echo(f"  Imported from {import_from!r}: {', '.join(summary.tables_copied)}")
        if summary.schedule_vars_copied:
            click.echo(f"  Imported schedule vars: {', '.join(summary.schedule_vars_copied)}")
        for warning in summary.warnings:
            click.echo(f"  Warning: {warning}")

    if inst.mode == "network" and not skip_proxy_setup:
        _offer_proxy_setup(inst, confirm=confirm)

    if not skip_ollama_check:
        _offer_ollama_setup(inst, confirm=confirm)


def _offer_proxy_setup(instance: Instance, *, confirm) -> None:
    """Automatic tail of `create` for network-mode instances: detect an
    existing reverse proxy and offer to configure it for this instance, or
    offer to install a fresh LinuxServer SWAG container and configure that
    if none is running. Same two branches `job-squire proxy NAME` already
    implements (ops/proxy.py's `provision_instance_proxy`/
    `detect_existing_proxy`) -- this just folds the offer into `create`
    itself, gated behind its own confirm prompt either way, since
    bootstrap.sh hands off straight into `create` and an operator following
    that path has no reason to already know `job-squire proxy` exists as a
    separate command (see the "did not put the file down anywhere"
    diagnosis that prompted this).

    Best-effort only, same as `_offer_ollama_setup` below: any failure here
    is reported and swallowed rather than raised, so a proxy hiccup never
    undoes an otherwise-successful `create`. `confirm` is the same callable
    `create` already built from `--yes`, so `--yes` skips this prompt too,
    same as it does for the container runtime and Ollama.
    """
    try:
        existing = proxy_ops.detect_existing_proxy(instance.runtime)
    except Exception as exc:  # pragma: no cover - detection is normally infallible; defensive only
        click.echo(f"\n(Skipped reverse-proxy check: {exc})")
        return

    if existing is not None:
        prompt = (
            f"\nAn existing reverse proxy ({existing.kind}) was found on this machine -- "
            f"configure it for {instance.name!r} now?"
        )
    else:
        prompt = (
            f"\nNo reverse proxy was found on this machine. Install a LinuxServer SWAG "
            f"container and configure it for {instance.name!r} now?"
        )
    if not confirm(prompt):
        click.echo(f"  Skipped. Run `job-squire proxy {instance.name}` later to configure a reverse proxy.")
        return

    try:
        result = proxy_ops.provision_instance_proxy(
            instance, root=Path(instance.data_dir), install_if_missing=True,
            confirm=lambda _msg: True,  # consent already captured above
        )
    except proxy_ops.ProxyError as exc:
        click.echo(f"  Reverse proxy setup failed: {exc}")
        click.echo(f"  Re-run later with `job-squire proxy {instance.name}`.")
        return

    click.echo(f"  Reverse proxy provisioned ({result.proxy.kind}).")
    if result.pasta_note:
        click.echo(f"  Note: {result.pasta_note}")
    if result.installed_swag:
        click.echo(f"  Installed a new SWAG container (config at {result.proxy.config_dir}).")
        click.echo(
            "  DNS/TLS validation isn't fully configured yet -- run `job-squire dns duckdns` or "
            "`job-squire dns cloudflare` next; network mode isn't considered fully configured without it."
        )
    click.echo(f"  Web conf installed: {result.web_conf_path}")
    click.echo(f"  MCP conf installed: {result.mcp_conf_path}")
    click.echo("  Proxy reloaded.")


def _offer_ollama_setup(instance: Instance, *, confirm) -> None:
    """Automatic tail of `create`: once the instance's container is up,
    check this host's local-AI capability (ops/ollama_assist.py) and, if
    the machine can reasonably run local models, offer to install Ollama
    (if missing) or configure it for this instance (if already installed).
    Mirrors `job-squire ollama check`/`setup` above, but triggered
    automatically as part of bootstrap rather than requiring the operator
    to know those subcommands exist -- see docs/PLAN-ollama-assist.md.

    Best-effort only: any failure here is reported and swallowed rather
    than raised, so a detection/install/configure hiccup never undoes an
    otherwise-successful `create`. `confirm` is the same callable `create`
    already built from `--yes` (`assume_yes`), so `--yes` skips this
    prompt too, same as it does for the container runtime.
    """
    try:
        caps = ollama_assist.detect_host_capabilities()
    except Exception as exc:  # pragma: no cover - detection is normally infallible; defensive only
        click.echo(f"\n(Skipped local-AI check: {exc})")
        return

    rec = ollama_assist.recommend(caps)
    if rec is None:
        # This machine can't run local models well -- say nothing further;
        # the operator didn't ask about Ollama and can't use it here anyway.
        return

    click.echo(f"\nThis machine can run local AI models via Ollama (tier: {rec.tier}).")
    click.echo(f"  {rec.description}")

    if caps.ollama_installed:
        prompt = (
            f"Ollama is already installed -- configure {instance.name!r} to use it now? "
            f"(pulls ~{rec.approx_download_gb:.0f} GB of models)"
        )
    else:
        prompt = (
            f"Install Ollama and configure {instance.name!r} to use it for local, private AI "
            f"analysis? (installs Ollama, pulls ~{rec.approx_download_gb:.0f} GB of models)"
        )
    if not confirm(prompt):
        click.echo(f"  Skipped. Run `job-squire ollama setup {instance.name}` later if you change your mind.")
        return

    try:
        result = ollama_assist.run_setup(
            Path(instance.data_dir), runtime=instance.runtime,
            container_name=derive_compose_project(instance.name),
            confirm=lambda _msg: True,  # consent already captured above
        )
    except ollama_assist.OllamaAssistError as exc:
        click.echo(f"  Ollama setup failed: {exc}")
        click.echo(f"  Re-run later with `job-squire ollama setup {instance.name}`.")
        return

    if result.provider_configured:
        click.echo(f"  Configured Ollama provider for {instance.name!r}: base_url={result.base_url}")
    if result.automatic_features_enabled:
        click.echo("  Enabled Automatic AI Features (auto-triage/follow-up drafts/weekly review can now run).")
    if result.roundtrip_ok is True:
        click.echo(f"  Round-trip test: ok (model replied: {result.roundtrip_detail!r})")
    elif result.roundtrip_ok is False:
        click.echo(f"  Round-trip test: FAILED -- {result.roundtrip_detail}")


# ── start / stop / restart ───────────────────────────────────────────────


@click.command(help="Start an existing instance's container.")
@click.argument("name")
def start(name):
    try:
        lifecycle.start_instance(name)
    except lifecycle.LifecycleError as exc:
        _handle_lifecycle_error(exc)
    click.echo(f"Instance {name!r} started.")


@click.command(help="Stop a running instance's container.")
@click.argument("name")
def stop(name):
    try:
        lifecycle.stop_instance(name)
    except lifecycle.LifecycleError as exc:
        _handle_lifecycle_error(exc)
    click.echo(f"Instance {name!r} stopped.")


@click.command(help="Restart an instance's container.")
@click.argument("name")
def restart(name):
    try:
        lifecycle.restart_instance(name)
    except lifecycle.LifecycleError as exc:
        _handle_lifecycle_error(exc)
    click.echo(f"Instance {name!r} restarted.")


# ── update / rollback ──────────────────────────────────────────────────


def _run_self_update(skip: bool, cli_version: str | None) -> None:
    """Bring the CLI itself up to date before any instance is touched
    (see ops/self_update.py). A failed self-update is a warning, not a
    fatal error -- an operator offline, or hitting a flaky GitHub API,
    should still be able to move an already-pulled image onto a running
    instance; --skip-self-update opts out of even trying."""
    if skip:
        return
    try:
        result = self_update.self_update(cli_version)
    except self_update.SelfUpdateError as exc:
        click.echo(f"Warning: could not update the job-squire CLI itself: {exc}", err=True)
        return
    if result.updated:
        click.echo(f"job-squire CLI updated: {result.previous_version} -> {result.new_version} ({result.tag})")
    else:
        click.echo(f"job-squire CLI already up to date ({result.previous_version}, {result.tag}).")


@click.command(help="Update the CLI itself, then an instance to a new image version "
                     "(or roll back to its previous one).")
@click.argument("name", required=False)
@click.option("--all", "all_instances", is_flag=True, default=False,
              help="Update every registered instance instead of one NAME.")
@click.option("--version", default=None,
              help="Instance image tag to move to (default: latest). Accepts a bare tag or a full image ref.")
@click.option("--rollback", "do_rollback", is_flag=True, default=False,
              help="Move instance(s) back to the image they were running before their last update, "
                   "instead of moving forward. Cannot be combined with --version.")
@click.option("--skip-self-update", is_flag=True, default=False,
              help="Don't update the job-squire CLI itself first -- only move instance(s).")
@click.option("--cli-version", default=None,
              help="Pin the CLI self-update to this released version instead of the latest (ignored "
                   "with --skip-self-update).")
def update(name, all_instances, version, do_rollback, skip_self_update, cli_version):
    if do_rollback and version is not None:
        _fail("Choose either --version or --rollback, not both.")
    if all_instances and name:
        _fail("Choose either an instance NAME or --all, not both.")

    _run_self_update(skip_self_update, cli_version)

    if not all_instances and not name:
        return  # bare `job-squire update`: self-update only, no instance to move.

    # Real instance existence is validated inside lifecycle.update_instance/
    # rollback_instance itself (InstanceNotFoundError), same as before this
    # command grew --all -- no separate registry lookup here for the
    # single-NAME case, so a caller that's mocked lifecycle.update_instance
    # directly (as the tests below do) doesn't need the registry populated.
    target_names = [inst.name for inst in list_instances()] if all_instances else [name]
    if all_instances and not target_names:
        _fail("No instances are registered -- nothing to update.")

    verb = "rolled back" if do_rollback else "updated"
    for target_name in target_names:
        try:
            if do_rollback:
                result = lifecycle.rollback_instance(target_name)
            else:
                result = lifecycle.update_instance(target_name, version=version or "latest")
        except lifecycle.LifecycleError as exc:
            _handle_lifecycle_error(exc)
        click.echo(f"Instance {target_name!r} {verb}: {result.previous_image} -> {result.new_image}")
        if result.health is not None:
            health_status = result.health.get("Health", {}).get("Status") or result.health.get("Status")
            click.echo(f"  Health: {health_status}")


# ── status / list ─────────────────────────────────────────────────────────


def _print_statuses(statuses: list[lifecycle.InstanceStatus]) -> None:
    if not statuses:
        click.echo("No instances registered. Run `job-squire create` to make one.")
        return
    click.echo(f"{'NAME':<20}{'MODE':<10}{'HEALTH':<14}{'RUNTIME':<10}{'URL'}")
    for entry in statuses:
        inst = entry.instance
        click.echo(f"{inst.name:<20}{inst.mode:<10}{entry.health:<14}{inst.runtime:<10}{inst.public_url}")
        for drift in entry.drift:
            click.echo(f"    drift: {drift}")


@click.command(name="list", help="List all registered instances (see `job-squire query list` for jobs).")
def list_instances_cmd():
    _print_statuses(lifecycle.list_status())


@click.command(help="Show health and drift for one instance, or all instances if NAME is omitted.")
@click.argument("name", required=False)
def status(name):
    if not name:
        _print_statuses(lifecycle.list_status())
        return
    instance = lifecycle.get_instance(name)
    if instance is None:
        _fail(f"No instance named {name!r} is registered.")
    _print_statuses([lifecycle.status_for(instance)])


# ── remove ────────────────────────────────────────────────────────────────


@click.command(help="Tear down an instance and update the registry.")
@click.argument("name")
@click.option("--keep-data/--delete-data", "keep_data", default=None,
              help="Skip the prompt: force keep or delete the instance's data -- both its named "
                   "Docker volume (database, uploads) and its host data directory (SECRET_KEY).")
@click.option("--remove-image/--keep-image", "remove_image", default=False, show_default=True,
              help="Also remove the instance's container image with 'rmi' -- but only if no other "
                   "registered instance still references it. 'compose down' alone never removes "
                   "the image it was running.")
@click.option("--skip-proxy-cleanup", "skip_proxy_cleanup", is_flag=True, default=False,
              help="Don't offer to remove this instance's reverse-proxy configuration (and, if it "
                   "was the last one using it, the CLI-installed SWAG proxy) after removing a "
                   "network-mode instance.")
@click.option("--skip-tailscale-cleanup", "skip_tailscale_cleanup", is_flag=True, default=False,
              help="Don't offer to turn off Tailscale Serve after removing a local-mode instance "
                   "that had it enabled (and, if it was the last one using it and job-squire "
                   "installed Tailscale, don't offer to remove Tailscale itself).")
@click.option("--yes", "assume_yes", is_flag=True, default=False,
              help="Don't prompt; without --keep-data/--delete-data this keeps the data (the safe default).")
def remove(name, keep_data, remove_image, skip_proxy_cleanup, skip_tailscale_cleanup, assume_yes):
    instance = _require_instance(name)

    # Read *before* teardown: `tailscale.json` lives inside the instance's
    # own data_dir (ops/tailscale.py -- there's no room for this in the
    # fixed registry schema), so with --delete-data it's gone by the time
    # `_offer_tailscale_removal` would otherwise get to look, and Serve
    # would be silently left on for a container that no longer exists.
    tailscale_state = None
    if instance.mode == "local" and not skip_tailscale_cleanup:
        try:
            tailscale_state = tailscale_ops.read_state(Path(instance.data_dir))
        except tailscale_ops.TailscaleError:
            tailscale_state = None  # unreadable -- nothing to safely offer

    confirm_delete = None if (keep_data is not None or assume_yes) else click.confirm
    try:
        result = lifecycle.remove_instance(
            name, keep_data=keep_data, confirm_delete=confirm_delete, remove_image=remove_image,
        )
    except lifecycle.LifecycleError as exc:
        _handle_lifecycle_error(exc)
    click.echo(f"Instance {result.name!r} removed.")
    click.echo(f"Data directory {'kept' if result.data_kept else 'deleted'}: {result.data_dir}")
    if not result.data_kept:
        if result.volumes_removed:
            click.echo(f"Data volume(s) removed: {', '.join(result.volumes_removed)}")
        else:
            click.echo("No data volume found to remove (already gone, or never created).")
    if remove_image:
        if result.image_removed:
            click.echo(f"Image removed: {result.image}")
        elif result.image:
            click.echo(f"Image kept ({result.image}): {result.image_kept_reason}")
    if result.query_config_cleared:
        click.echo("MCP query config (endpoint/token) cleared.")

    confirm = (lambda _msg: True) if assume_yes else click.confirm
    if instance.mode == "network" and not skip_proxy_cleanup:
        _offer_proxy_removal(instance, confirm=confirm)
    if (instance.mode == "local" and not skip_tailscale_cleanup and tailscale_state is not None
            and tailscale_state.stage != tailscale_ops.STAGE_NONE):
        _offer_tailscale_removal(instance, tailscale_state, confirm=confirm)


def _offer_tailscale_removal(instance: Instance, state, *, confirm) -> None:
    """Tail of `remove` for a local-mode instance that had Tailscale Serve
    on. Two steps:

    1. Turn Serve off for this instance's two ports -- otherwise
       `tailscale serve` keeps forwarding that tailnet HTTPS port to a
       container that no longer exists, the same dead-upstream problem
       `_offer_proxy_removal` fixes for a reverse proxy, just at the host
       level instead of nginx's. Turns the ports off directly
       (`tailscale_ops.disable_serve_port`) rather than the full
       `disable_tailscale_serve` orchestration, which assumes a live
       container to recreate with reverted env vars -- not true here; the
       container, and possibly the whole data directory (`--delete-data`),
       is already gone by the time this runs.
    2. Only if that succeeded (declining step 1 leaves the mapping
       logically "still in use," same as declining `_offer_proxy_removal`'s
       conf-removal leaves confs the later SWAG-teardown check still
       finds), hand off to `_offer_tailscale_client_removal_if_unused`,
       which offers to remove the Tailscale client itself if job-squire
       installed it and no other instance still uses it.
    """
    if not confirm(
        f"\nTailscale Serve is still on for {instance.name!r} (tailnet ports {state.web_port}/"
        f"{state.mcp_port}) -- turn it off now?"
    ):
        click.echo(
            f"  Skipped. Turn it off later by hand: `tailscale serve --https={state.web_port} off` "
            f"and `tailscale serve --https={state.mcp_port} off`."
        )
        return

    try:
        if state.web_port is not None:
            tailscale_ops.disable_serve_port(state.web_port)
        if state.mcp_port is not None:
            tailscale_ops.disable_serve_port(state.mcp_port)
    except tailscale_ops.TailscaleError as exc:
        click.echo(f"  Failed to turn off Tailscale Serve: {exc}")
        return
    click.echo(f"  Turned off Tailscale Serve on ports {state.web_port} and {state.mcp_port}.")

    _offer_tailscale_client_removal_if_unused(confirm=confirm)


def _offer_tailscale_client_removal_if_unused(*, confirm) -> None:
    """Shared tail for every place that can leave the Tailscale *client*
    installed but no longer needed: `_offer_tailscale_removal` above (after
    `remove` tears down a single Tailscale-enabled instance) and
    `tailscale_disable_cmd` (after `tailscale disable` turns Serve off for
    an instance that stays registered). Both call this only once Serve
    itself is confirmed off for the instance in question -- declining that
    upstream step leaves the mapping "still in use" and this is never
    reached.

    Offers removal only if both hold: job-squire is the one that installed
    the client in the first place (`tailscale_ops.load_tailscale_choice`
    -- never true for a client the operator already had running before
    `ensure_tailscale_ready` ran), and no *other* registered instance
    still has Tailscale Serve enabled. No self-exclusion is needed in
    either caller: `remove`'s instance is already gone from the registry
    by the time this runs, and `disable`'s instance's own state was just
    flipped to `enabled=False` by `disable_tailscale_serve`, so checking
    every registered instance's on-disk state (including its own) is
    always correct.
    """
    choice = tailscale_ops.load_tailscale_choice()
    if not choice or choice.get("source") != "installed":
        return
    if _any_other_instance_has_tailscale_enabled():
        return

    if not confirm(
        "No instance is using Tailscale anymore, and job-squire installed it on this "
        "machine -- remove it entirely too?"
    ):
        click.echo("  Skipped. Remove it later by hand if you change your mind.")
        return

    try:
        tailscale_ops.remove_tailscale()
    except tailscale_ops.TailscaleError as exc:
        click.echo(f"  Failed to remove Tailscale: {exc}")
        return
    click.echo("  Removed Tailscale.")


def _any_other_instance_has_tailscale_enabled() -> bool:
    """True if any currently-registered instance has Tailscale Serve on.
    Safe to call with no self-exclusion from either of
    `_offer_tailscale_client_removal_if_unused`'s two callers -- see that
    function's docstring for why."""
    for inst in list_instances():
        try:
            if tailscale_ops.read_state(Path(inst.data_dir)).stage != tailscale_ops.STAGE_NONE:
                return True
        except tailscale_ops.TailscaleError:
            continue
    return False


def _offer_proxy_removal(instance: Instance, *, confirm) -> None:
    """Tail of `remove` for a network-mode instance -- the reverse of
    `_offer_proxy_setup` above. Two independent offers:

    1. If a reverse proxy is currently running and this instance's own
       web/MCP confs are sitting in it, offer to delete them and reload --
       otherwise they're dead weight nginx keeps trying (and failing) to
       route to, for a container that's already gone by the time this
       runs.
    2. Only if all three hold -- it's the CLI's own managed SWAG install
       (`proxy_ops.is_managed_swag`, never a third-party proxy the operator
       already had running, same scope guard `ops/dns.py` uses), nothing
       else is using it (no other instance's confs left in its proxy-confs
       directory), and this was the last instance (no other *registered*
       network-mode instance remains either -- checked independently of the
       confs sweep, since a registered instance whose confs went missing
       some other way would otherwise slip past a confs-only check) --
       additionally offer to tear the whole thing down. There is no
       separate "per-instance DNS configuration" to remove -- `ops/dns.py`
       configures the one shared SWAG install for every network-mode
       instance behind it (DuckDNS token, Cloudflare credentials, the
       Let's Encrypt certificate all live in *its* config directory, not
       per instance) -- so removing "the DNS configuration" only makes
       sense once nothing is left that still needs it.

    Best-effort, same shape as `_offer_proxy_setup`: the instance is
    already gone from the registry by the time this runs, so a failure
    here is reported, never raised -- there's nothing left to roll back,
    only stale proxy/DNS state to flag for a manual follow-up.
    """
    try:
        existing = proxy_ops.detect_existing_proxy(instance.runtime)
    except Exception as exc:  # pragma: no cover - detection is normally infallible; defensive only
        click.echo(f"\n(Skipped reverse-proxy check: {exc})")
        return
    if existing is None:
        return  # nothing running to clean up

    confs_dir = existing.config_dir.joinpath(*proxy_ops.PROXY_CONFS_SUBPATH)
    web_name, mcp_name = proxy_ops.conf_filenames(instance.name)
    if not any((confs_dir / n).exists() for n in (web_name, mcp_name)):
        return  # a proxy is running, but this instance was never configured into it

    if not confirm(
        f"\nRemove the reverse-proxy configuration for {instance.name!r} from the running "
        f"{existing.kind} proxy now?"
    ):
        click.echo(
            f"  Skipped. Its confs are still at {confs_dir} -- remove them by hand later if you want."
        )
        return

    for path in proxy_ops.remove_confs(existing, instance_name=instance.name):
        click.echo(f"  Removed {path}")
    try:
        proxy_ops.reload_proxy(existing, runtime=instance.runtime)
        click.echo("  Proxy reloaded.")
    except proxy_ops.ProxyError as exc:
        click.echo(f"  Confs removed, but reloading the proxy failed: {exc}")

    if not proxy_ops.is_managed_swag(existing):
        return
    if any(confs_dir.glob("*job-squire-*.subdomain.conf")):
        return  # another instance still has confs in this SWAG -- leave it and its DNS/TLS config alone
    if any(i.mode == "network" for i in list_instances()):
        return  # another registered network-mode instance still exists, even if its confs are missing

    if not confirm(
        "No other instance is using the CLI-installed SWAG proxy anymore -- remove it entirely too? "
        "This also deletes its DNS/TLS configuration (DuckDNS/Cloudflare credentials, the Let's "
        "Encrypt certificate) -- there's no way back from this short of running `job-squire proxy` "
        "and `job-squire dns` again from scratch for whatever instance needs a proxy next."
    ):
        click.echo(f"  Skipped. Remove it later by hand at {proxy_ops.swag_root()} if you change your mind.")
        return

    try:
        proxy_ops.remove_managed_swag(instance.runtime)
    except proxy_ops.ProxyError as exc:
        click.echo(f"  Failed to remove the SWAG proxy: {exc}")
        return
    click.echo("  Removed the CLI-installed SWAG proxy and its DNS/TLS configuration.")


# ── uninstall ────────────────────────────────────────────────────────────
# Removes every registered instance and, by default, each instance's
# container image (unlike `remove`, where image cleanup stays opt-in --
# see ops/uninstall.py's module docstring), then (opt-in) the container
# runtime job-squire itself installed, then the CLI's own venv and PATH
# entry, then two more offers mirroring what `remove` does for a single
# instance, just asked once each for the whole batch: any network-mode
# instances' reverse-proxy confs and, if it's the CLI's own SWAG install
# and nothing else needs it, SWAG itself (`_offer_proxy_cleanup_for_
# uninstall`); and any local-mode instances that had Tailscale Serve on
# (`_offer_tailscale_cleanup_for_uninstall` -- job-squire never installs
# the Tailscale client itself, only ever the per-instance Serve port
# mappings, so there's no equivalent "installation" step to remove there).
# Not part of the original C1-C12 grammar; added because getting
# job-squire *off* a machine matters as much as getting it on, and the
# bootstrap scripts already modify PATH and (via `create`) may have
# installed a runtime, so the CLI should be able to fully reverse both, on
# request.


@click.command(help="Uninstall job-squire: remove every registered instance, optionally the "
                     "container runtime it installed, and the CLI itself.")
@click.option("--keep-data/--delete-data", "keep_data", default=None,
              help="Skip the per-instance prompt: force keep or delete every instance's data -- "
                   "both its named Docker volume (database, uploads) and its host data directory "
                   "(SECRET_KEY).")
@click.option("--remove-runtime/--keep-runtime", "remove_runtime", default=False, show_default=True,
              help="Also uninstall the container runtime (Podman/OrbStack/Docker Desktop) -- but "
                   "only if job-squire installed it itself; a runtime that was already working on "
                   "this machine before job-squire is never touched.")
@click.option("--remove-image/--keep-image", "remove_image", default=None,
              help="Remove each instance's container image with 'rmi' once nothing else "
                   "references it. This is the default for uninstall (unlike 'remove', which "
                   "leaves images alone unless asked) -- 'compose down' alone never removes the "
                   "image it was running, and an uninstall is normally a full teardown. Without "
                   "either flag, you're asked whether to keep the image instead; the prompt "
                   "defaults to No (remove).")
@click.option("--yes", "assume_yes", is_flag=True, default=False,
              help="Don't prompt; without --keep-data/--delete-data this keeps every instance's "
                   "data (the safe default), without --remove-runtime the runtime is never "
                   "removed even if job-squire installed it, and without --keep-image every "
                   "instance's image is removed (the default for uninstall).")
@click.option("--skip-proxy-cleanup", "skip_proxy_cleanup", is_flag=True, default=False,
              help="Don't offer to remove network-mode instances' reverse-proxy configuration (and, "
                   "if it's the CLI-installed SWAG proxy and nothing else was using it, SWAG itself).")
@click.option("--skip-tailscale-cleanup", "skip_tailscale_cleanup", is_flag=True, default=False,
              help="Don't offer to turn off Tailscale Serve for local-mode instances that had it "
                   "enabled, or to remove Tailscale itself if job-squire installed it.")
def uninstall(keep_data, remove_runtime, remove_image, assume_yes, skip_proxy_cleanup, skip_tailscale_cleanup):
    instances = list_instances()
    if instances:
        click.echo("This removes every registered instance: " + ", ".join(i.name for i in instances))
    else:
        click.echo("No instances are registered.")

    # Snapshotted *before* `uninstall_everything` runs, same reason `remove`
    # reads it before `lifecycle.remove_instance`: with --delete-data each
    # instance's data_dir (where tailscale.json lives) is gone by the time
    # the cleanup offer at the bottom of this function would otherwise look.
    tailscale_states: list[tuple[Instance, "tailscale_ops.TailscaleState"]] = []
    if not skip_tailscale_cleanup:
        for inst in instances:
            if inst.mode != "local":
                continue
            try:
                state = tailscale_ops.read_state(Path(inst.data_dir))
            except tailscale_ops.TailscaleError:
                continue
            if state.stage != tailscale_ops.STAGE_NONE:
                tailscale_states.append((inst, state))

    # This is the one prompt --yes can't skip past silently: it gates the
    # whole operation, not just a single instance's data. Defaults to "no"
    # -- pressing Enter must never uninstall anything -- and --yes is the
    # explicit, opt-in way to bypass it for scripted use.
    if not assume_yes and not click.confirm(
        "Uninstall job-squire? This tears down every registered instance's container "
        "(data is kept by default -- see --delete-data), and also removes the CLI itself "
        "and its PATH entry if this looks like a bootstrap.sh/.ps1 install.",
        default=False,
    ):
        click.echo("Aborted -- nothing was uninstalled.")
        return

    confirm_delete = None if (keep_data is not None or assume_yes) else click.confirm
    confirm_runtime = None if assume_yes else click.confirm

    # Unlike keep_data/remove_runtime, an uninstall's default *is* to remove
    # the image -- --remove-image/--keep-image on the command line wins
    # outright; otherwise --yes proceeds with that same default (remove);
    # otherwise ask, defaulting the prompt itself to "No" (don't keep, i.e.
    # remove) so pressing Enter matches the stated default.
    if remove_image is None:
        remove_image = True if assume_yes else not click.confirm(
            "Keep the container image(s) instead of removing them?", default=False,
        )

    try:
        result = uninstall_ops.uninstall_everything(
            keep_data=keep_data, confirm_delete_data=confirm_delete,
            remove_runtime=remove_runtime, confirm_runtime=confirm_runtime,
            remove_image=remove_image,
        )
    except lifecycle.LifecycleError as exc:
        _handle_lifecycle_error(exc)
    except uninstall_ops.UninstallError as exc:
        _fail(str(exc))

    for name in result.instances_removed:
        line = f"  {name}: data {'kept' if result.data_kept[name] else 'deleted'}"
        if not result.data_kept[name]:
            volumes = result.volumes_removed.get(name) or []
            line += f", volume(s) removed: {', '.join(volumes)}" if volumes else ", no data volume found"
        if remove_image:
            if result.image_removed.get(name):
                line += ", image removed"
            else:
                reason = result.image_kept_reason.get(name)
                line += f", image kept{f' ({reason})' if reason else ''}"
        else:
            line += ", image kept"
        click.echo(line)

    if result.runtime_removed:
        click.echo(f"Runtime removed: {result.runtime_removed}")
    elif remove_runtime:
        click.echo("Runtime not removed (job-squire didn't install it, or removal was declined).")
    else:
        click.echo("Runtime left in place (pass --remove-runtime to also uninstall it).")

    if result.cli_removed:
        click.echo(f"job-squire CLI removed from {result.cli_removed}")
        updated = [str(p) for p in result.rc_files_updated]
        if result.windows_path_updated:
            updated.append("your Windows User PATH")
        if updated:
            click.echo("  PATH entry removed from: " + ", ".join(updated))
            click.echo("Open a new terminal for the PATH change to take effect.")
        elif os.name == "nt":
            click.echo(
                "  No PATH entry was found to remove in your Windows User PATH -- if a job-squire "
                "entry is still there, remove it under Settings > System > About > Advanced system "
                "settings > Environment Variables."
            )
        else:
            click.echo(
                "  No PATH entry was found to remove in ~/.zshrc, ~/.bashrc, or ~/.profile -- "
                "if a job-squire line is still there, remove it by hand."
            )
    else:
        click.echo(
            "job-squire's own files weren't removed automatically (this doesn't look like a "
            "bootstrap.sh/.ps1 install). If you installed it with pip, remove it with:\n"
            "    pip uninstall job-squire-cli"
        )

    confirm = (lambda _msg: True) if assume_yes else click.confirm
    if not skip_proxy_cleanup:
        network_instances = [i for i in instances if i.mode == "network"]
        _offer_proxy_cleanup_for_uninstall(network_instances, confirm=confirm)
    if not skip_tailscale_cleanup:
        _offer_tailscale_cleanup_for_uninstall(tailscale_states, confirm=confirm)


def _offer_tailscale_cleanup_for_uninstall(
    tailscale_states: "list[tuple[Instance, tailscale_ops.TailscaleState]]", *, confirm,
) -> None:
    """Tail of `uninstall`, mirroring `_offer_tailscale_removal` above but
    for the whole batch: one combined prompt covering every local-mode
    instance that had Tailscale Serve on, instead of asking once per
    instance. `tailscale_states` is the snapshot `uninstall` took before
    `uninstall_everything` ran (see the comment where it's built) --
    reading it now would find nothing, since each instance's data_dir
    (and `tailscale.json` with it) may already be gone.

    Then, unconditionally (regardless of whether `tailscale_states` was
    empty -- unlike `_offer_tailscale_removal`'s per-instance "last
    instance" check, `uninstall` has already removed *every* registered
    instance by the time this runs, so there's no "is anything else still
    using it" question left to ask): if job-squire is the one that
    installed the Tailscale client (`tailscale_ops.load_tailscale_choice`),
    offer to remove it entirely.
    """
    if tailscale_states:
        names = ", ".join(inst.name for inst, _ in tailscale_states)
        if confirm(
            f"\nTailscale Serve is still on for {len(tailscale_states)} just-uninstalled "
            f"instance(s) ({names}) -- turn it off now?"
        ):
            for inst, state in tailscale_states:
                try:
                    if state.web_port is not None:
                        tailscale_ops.disable_serve_port(state.web_port)
                    if state.mcp_port is not None:
                        tailscale_ops.disable_serve_port(state.mcp_port)
                except tailscale_ops.TailscaleError as exc:
                    click.echo(f"  Failed to turn off Tailscale Serve for {inst.name!r}: {exc}")
                    continue
                click.echo(
                    f"  Turned off Tailscale Serve for {inst.name!r} (ports {state.web_port} "
                    f"and {state.mcp_port})."
                )
        else:
            click.echo(
                "  Skipped. Turn it off later by hand with `tailscale serve --https=<port> off` "
                "for each port it was using."
            )

    choice = tailscale_ops.load_tailscale_choice()
    if not choice or choice.get("source") != "installed":
        return

    if not confirm("\njob-squire installed Tailscale on this machine -- remove it entirely too?"):
        click.echo("  Skipped. Remove it later by hand if you change your mind.")
        return

    try:
        tailscale_ops.remove_tailscale()
    except tailscale_ops.TailscaleError as exc:
        click.echo(f"  Failed to remove Tailscale: {exc}")
        return
    click.echo("  Removed Tailscale.")


def _offer_proxy_cleanup_for_uninstall(network_instances: list[Instance], *, confirm) -> None:
    """Tail of `uninstall`, mirroring `_offer_proxy_removal` above but for
    a bulk teardown: covers every network-mode instance `uninstall` just
    removed in one pass instead of asking once per instance -- `uninstall`
    already asked one big up-front "uninstall everything?" confirmation,
    so re-litigating that per instance here would just be noise. The same
    three-condition SWAG-teardown gate `remove` uses still applies --
    nothing else using it, this was the last instance, and it's the CLI's
    own install -- and for uninstall "last instance" is trivially
    satisfied once every registered instance really is gone, which by
    this point in the function it is (`uninstall_everything` already ran).

    `network_instances` is the list of network-mode `Instance` objects
    *as registered before* `uninstall_everything` ran (the caller captures
    it from the same `list_instances()` call `uninstall` already made for
    its opening summary line) -- by the time this runs they're gone from
    the registry, so this is the only record left of which ones were
    network-mode and need their confs checked.
    """
    if not network_instances:
        return  # nothing was network-mode -- no proxy concern at all

    runtime = network_instances[0].runtime
    try:
        existing = proxy_ops.detect_existing_proxy(runtime)
    except Exception as exc:  # pragma: no cover - detection is normally infallible; defensive only
        click.echo(f"\n(Skipped reverse-proxy check: {exc})")
        return
    if existing is None:
        return

    confs_dir = existing.config_dir.joinpath(*proxy_ops.PROXY_CONFS_SUBPATH)
    with_confs = [
        inst for inst in network_instances
        if any((confs_dir / n).exists() for n in proxy_ops.conf_filenames(inst.name))
    ]
    if with_confs:
        names = ", ".join(inst.name for inst in with_confs)
        if confirm(
            f"\nRemove the just-uninstalled instance(s)' reverse-proxy configuration from the "
            f"running {existing.kind} proxy now? ({names})"
        ):
            for inst in with_confs:
                for path in proxy_ops.remove_confs(existing, instance_name=inst.name):
                    click.echo(f"  Removed {path}")
            try:
                proxy_ops.reload_proxy(existing, runtime=runtime)
                click.echo("  Proxy reloaded.")
            except proxy_ops.ProxyError as exc:
                click.echo(f"  Confs removed, but reloading the proxy failed: {exc}")
        else:
            click.echo(
                f"  Skipped. Their confs are still at {confs_dir} -- remove them by hand later if you want."
            )

    if not proxy_ops.is_managed_swag(existing):
        return
    if any(confs_dir.glob("*job-squire-*.subdomain.conf")):
        return  # something not covered by this uninstall still has confs in this SWAG

    if not confirm(
        "No instance is using the CLI-installed SWAG proxy anymore -- remove it entirely too? "
        "This also deletes its DNS/TLS configuration (DuckDNS/Cloudflare credentials, the Let's "
        "Encrypt certificate) -- there's no way back from this short of running `job-squire proxy` "
        "and `job-squire dns` again from scratch for whatever instance needs a proxy next."
    ):
        click.echo(f"  Skipped. Remove it later by hand at {proxy_ops.swag_root()} if you change your mind.")
        return

    try:
        proxy_ops.remove_managed_swag(runtime)
    except proxy_ops.ProxyError as exc:
        click.echo(f"  Failed to remove the SWAG proxy: {exc}")
        return
    click.echo("  Removed the CLI-installed SWAG proxy and its DNS/TLS configuration.")


# ── configure (MCP authentication + query-group token-config plumbing) ────
# OAuth 2.0/PKCE stays the default, untouched MCP flow in every mode --
# nothing is generated for it here. This command manages the one sanctioned
# alternative, the local `jsq_mcp_` static bearer token (loopback-only
# unless explicitly enabled on a network-reachable instance), and persists
# each instance's MCP endpoint plus a bearer token in query/config.py's
# mcp.json so `job-squire query` can use it without one supplied by hand.


def _derive_mcp_endpoint(instance: Instance) -> str:
    """Best-effort default the operator can override with --endpoint.

    Local mode: the loopback MCP port from the registry -- always accurate,
    since that's the exact port `create` published. Network mode: the
    registry only records the *web* public_url (Instance has no
    public_mcp_url/public_mcp_host field), so this falls back to the same
    `mcp-<hostname>` convention `create --mcp-hostname` defaults to
    (ops/lifecycle.py) -- accurate unless the operator picked a custom
    --mcp-hostname at creation time, in which case --endpoint corrects it.
    """
    if instance.mode == "local":
        return f"http://localhost:{instance.mcp_port or 9000}"
    hostname = urlparse(instance.public_url).hostname or instance.public_url
    return f"https://mcp-{hostname}"


def _existing_or_derived_endpoint(instance: Instance) -> str:
    entry = query_config.load_raw_config()["instances"].get(instance.name)
    if entry and entry.get("endpoint"):
        return entry["endpoint"]
    return _derive_mcp_endpoint(instance)


def _print_mcp_config(instance: Instance) -> None:
    # Path(instance.data_dir), not paths.instance_root(instance.name): the
    # registry's own recorded value is the source of truth for where an
    # instance actually lives, rather than re-deriving the default path and
    # assuming it matches.
    root = Path(instance.data_dir)
    click.echo(f"Instance: {instance.name}  (mode={instance.mode})")
    try:
        state = mcp_token.read_state(
            root, runtime=instance.runtime, container_name=derive_compose_project(instance.name),
        )
    except mcp_token.McpTokenError as exc:
        click.echo(f"  Static MCP token: unavailable -- {exc}")
        state = None
    if state is not None:
        label = "yes" if state.usable else ("expired" if state.active else "no")
        click.echo(f"  Static MCP token active: {label}")
        if state.active:
            click.echo(f"    created:    {state.created_at}")
            click.echo(f"    last used:  {state.last_used_at or '(never)'}")
            click.echo(f"    expires:    {state.expires_at or '(never, unless a TTL was set)'}")
        click.echo(f"    allow-network opt-in: {state.allow_network}")

    data = query_config.load_raw_config()
    entry = data["instances"].get(instance.name)
    click.echo(f"  Query config endpoint: {entry['endpoint'] if entry else '(not configured)'}")
    click.echo(f"  Query config token:    {'set' if entry and entry.get('token') else '(not set)'}")
    click.echo(f"  Default for `job-squire query`: {'yes' if data.get('default') == instance.name else 'no'}")
    click.echo("  OAuth 2.0/PKCE is the default MCP auth flow in every mode; the static token above")
    click.echo("  is the loopback-only escape hatch for headless clients.")


@click.command(help="Adjust an instance's settings, including MCP authentication.")
@click.argument("name")
@click.option("--mcp-token", "mcp_token_action", type=click.Choice(["generate", "rotate", "revoke"]),
              default=None,
              help="Manage the local jsq_mcp_ static bearer token. generate/rotate both mint a "
                   "fresh token (the app only ever keeps one active); generate refuses to clobber "
                   "an existing one, rotate requires one to already exist.")
@click.option("--ttl-hours", type=float, default=None,
              help="Optional expiry for a generated/rotated token (default: no expiry).")
@click.option("--allow-network/--no-allow-network", "allow_network", default=None,
              help="Explicit opt-in (or withdrawal) to allow the static token on a network-"
                   "reachable instance. Required alongside --mcp-token generate/rotate there; "
                   "never enabled implicitly.")
@click.option("--token", "manual_token", default=None,
              help="Manually set the query group's stored bearer token, e.g. an OAuth access "
                   "token obtained elsewhere. Alternative to --mcp-token. Or use --token-file / "
                   "JOB_SQUIRE_MANUAL_TOKEN to set one without putting it on argv.")
@click.option("--token-file", type=click.Path(exists=True, dir_okay=False, path_type=Path),
              default=None, help="Read the manual bearer token from this file's first line.")
@click.option("--endpoint", "manual_endpoint", default=None,
              help="Override the stored MCP endpoint (default: derived from the instance's "
                   "registry entry).")
@click.option("--set-default/--no-set-default", "set_default", default=None,
              help="Make this instance the query group's default (or clear it as default).")
@click.option("--show", "show_only", is_flag=True, default=False,
              help="Print the instance's current MCP auth configuration and exit.")
def configure(name, mcp_token_action, ttl_hours, allow_network, manual_token, token_file, manual_endpoint,
              set_default, show_only):
    instance = get_instance(name)
    if instance is None:
        _fail(f"No instance named {name!r} is registered.")

    manual_token = _resolve_secret(
        manual_token, token_file, "JOB_SQUIRE_MANUAL_TOKEN", prompt_label=None,
    )

    if mcp_token_action is not None and manual_token is not None:
        _fail("Choose either --mcp-token or --token, not both.")

    no_op = (
        show_only or (mcp_token_action is None and manual_token is None and manual_endpoint is None
                       and set_default is None and allow_network is None)
    )
    if no_op:
        _print_mcp_config(instance)
        return

    # Path(instance.data_dir), not paths.instance_root(instance.name): the
    # registry's own recorded value is the source of truth for where an
    # instance actually lives, rather than re-deriving the default path and
    # assuming it matches.
    root = Path(instance.data_dir)
    container_name = derive_compose_project(instance.name)

    if allow_network is not None and mcp_token_action is None:
        try:
            mcp_token.set_allow_network(root, allow_network, runtime=instance.runtime, container_name=container_name)
        except mcp_token.McpTokenError as exc:
            _fail(str(exc))
        click.echo(
            f"Static token network opt-in for {instance.name!r}: "
            f"{'enabled' if allow_network else 'disabled'}."
        )

    if mcp_token_action is not None:
        try:
            state = mcp_token.read_state(root, runtime=instance.runtime, container_name=container_name)
        except mcp_token.McpTokenError as exc:
            _fail(str(exc))

        if mcp_token_action == "generate" and state.usable:
            _fail(
                f"Instance {instance.name!r} already has an active MCP token. "
                f"Use --mcp-token rotate to replace it, or revoke first."
            )
        if mcp_token_action == "rotate" and not state.usable:
            _fail(f"No active MCP token for {instance.name!r} yet. Use --mcp-token generate.")

        if mcp_token_action == "revoke":
            mcp_token.revoke(root, runtime=instance.runtime, container_name=container_name)
            if manual_endpoint is not None or set_default is not None:
                query_config.set_instance(
                    instance.name, endpoint=(manual_endpoint or _existing_or_derived_endpoint(instance)),
                    clear_token=True, make_default=set_default,
                )
            else:
                query_config.clear_token(instance.name)
            click.echo(f"MCP token revoked for {instance.name!r}.")
            return

        effective_allow_network = allow_network if allow_network is not None else state.allow_network
        # Instance.mode alone can't see Tailscale reachability -- Tailscale
        # Serve deliberately keeps a Serve-fronted instance's mode at "local"
        # (see ops/tailscale.py's module docstring), so its own state
        # manifest is consulted too. Either way, the same explicit
        # --allow-network opt-in is what's required; nothing here is
        # allowed implicitly.
        tailnet_reachable = instance.mode == "local" and tailscale_ops.is_tailnet_reachable(root)
        if not mcp_token.is_static_token_allowed(instance.mode, effective_allow_network) or (
            tailnet_reachable and not effective_allow_network
        ):
            reachability = (
                "network-reachable (mode=network)" if instance.mode == "network"
                else "reachable over your tailnet (Tailscale Serve is enabled -- "
                     "see `job-squire tailscale status " + instance.name + "`)"
            )
            _fail(
                f"Instance {instance.name!r} is {reachability}. The static "
                f"token is refused there unless explicitly enabled -- pass --allow-network to "
                f"opt in, or prefer OAuth (the default flow) for a reachable instance."
            )
        if allow_network is not None:
            try:
                mcp_token.set_allow_network(root, allow_network, runtime=instance.runtime, container_name=container_name)
            except mcp_token.McpTokenError as exc:
                _fail(str(exc))

        try:
            secret_key = secrets_copy.read_secret_key(root)
        except secrets_copy.SecretsCopyError as exc:
            _fail(str(exc))

        token = mcp_token.write_new_token(
            root, secret_key, ttl_hours=ttl_hours, runtime=instance.runtime, container_name=container_name,
        )
        endpoint = manual_endpoint or _derive_mcp_endpoint(instance)
        query_config.set_instance(instance.name, endpoint=endpoint, token=token, make_default=set_default)

        click.echo(f"MCP token {mcp_token_action}d for {instance.name!r}: {token}")
        click.echo(
            f"  (save it now -- this is the only time it's shown; it's stored for "
            f"`job-squire query` at {query_config.config_path()})"
        )
        if ttl_hours and ttl_hours > 0:
            click.echo(f"  Expires in {ttl_hours} hour(s).")
        return

    # No --mcp-token action: manual endpoint/token/default-only adjustments.
    if manual_token is not None or manual_endpoint is not None or set_default is not None:
        endpoint = manual_endpoint or _existing_or_derived_endpoint(instance)
        query_config.set_instance(
            instance.name, endpoint=endpoint, token=manual_token, make_default=set_default,
        )
        parts = [f"endpoint={endpoint}"]
        if manual_token is not None:
            parts.append("token set")
        if set_default is True:
            parts.append("now default")
        elif set_default is False:
            parts.append("no longer default")
        click.echo(f"Updated MCP config for {instance.name!r}: {', '.join(parts)}.")


# ── backup / restore ──────────────────────────────────────────────────
# Every
# archive is mandatory-encrypted (ops/backup_crypto.py, Argon2id +
# AES-256-GCM) -- this command layer only ever handles the passphrase as a
# hidden-input prompt (or an explicit --passphrase for scripted use, which
# the help text warns against on a shared shell history) and never prints
# or logs it.


def _require_instance(name: str) -> Instance:
    instance = get_instance(name)
    if instance is None:
        _fail(f"No instance named {name!r} is registered.")
    return instance


@click.command(name="backup", help="Create a passphrase-encrypted backup archive of an instance.")
@click.argument("name", required=False)
@click.option("--all", "all_instances", is_flag=True, default=False,
              help="Back up every registered instance instead of one NAME.")
@click.option("--dest", "dest_dir", type=click.Path(file_okay=False, path_type=Path), default=None,
              help="Directory to write the archive(s) into (default: your home folder).")
@click.option("--format", "archive_format", type=click.Choice(["tgz", "zip"]), default="tgz", show_default=True)
@click.option("--passphrase", default=None,
              help="Backup passphrase. Omit to be prompted (recommended -- avoids leaving it in shell "
                   "history); or use --passphrase-file / JOB_SQUIRE_BACKUP_PASSPHRASE for scripted use "
                   "without putting it on argv at all.")
@click.option("--passphrase-file", type=click.Path(exists=True, dir_okay=False, path_type=Path),
              default=None, help="Read the backup passphrase from this file's first line.")
def backup_cmd(name, all_instances, dest_dir, archive_format, passphrase, passphrase_file):
    if all_instances and name:
        _fail("Choose either an instance NAME or --all, not both.")
    if not all_instances and not name:
        _fail("Specify an instance NAME, or pass --all to back up every registered instance.")

    targets = list_instances() if all_instances else [_require_instance(name)]
    if not targets:
        _fail("No instances are registered -- nothing to back up.")

    passphrase = _resolve_secret(
        passphrase, passphrase_file, "JOB_SQUIRE_BACKUP_PASSPHRASE",
        prompt_label="Backup passphrase", confirm=True,
    )
    click.echo(
        "This archive is encrypted with the passphrase above and cannot be restored without it "
        "-- there is no recovery. Write it down somewhere safe; a lost passphrase means a lost backup."
    )

    for instance in targets:
        try:
            result = backup.create_backup(instance, dest_dir=dest_dir, passphrase=passphrase, ext=archive_format)
        except lifecycle.LifecycleError as exc:
            _handle_lifecycle_error(exc)
        click.echo(f"Instance {instance.name!r} backed up to {result.archive_path}")


@click.command(name="restore", help="Restore an instance from a passphrase-encrypted backup archive.")
@click.argument("archive_path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--rename-to", default=None, help="Register the restored instance under a different name.")
@click.option("--overwrite", is_flag=True, default=False,
              help="Replace an existing instance of the same (or --rename-to) name instead of prompting.")
@click.option("--passphrase", default=None,
              help="Backup passphrase. Omit to be prompted (recommended -- avoids leaving it in shell "
                   "history); or use --passphrase-file / JOB_SQUIRE_BACKUP_PASSPHRASE for scripted use "
                   "without putting it on argv at all.")
@click.option("--passphrase-file", type=click.Path(exists=True, dir_okay=False, path_type=Path),
              default=None, help="Read the backup passphrase from this file's first line.")
@click.option("--image", default=None,
              help="Bring the restored instance up on this image instead of the one recorded in the backup.")
@click.option("--up/--no-up", "bring_up", default=True, show_default=True,
              help="Bring the restored instance up immediately after registering it.")
@click.option("--yes", "assume_yes", is_flag=True, default=False,
              help="Don't ask before installing a container runtime.")
def restore_cmd(archive_path, rename_to, overwrite, passphrase, passphrase_file, image, bring_up, assume_yes):
    passphrase = _resolve_secret(
        passphrase, passphrase_file, "JOB_SQUIRE_BACKUP_PASSPHRASE",
        prompt_label="Backup passphrase",
    )
    # SEC-08 follow-up (2026-09-08 audit): same unquoted docker-compose.yml
    # `image:` line as --image on `create` -- see its comment there.
    if image is not None:
        _reject_control_chars(image, "--image")

    try:
        opened = backup.open_backup(archive_path, passphrase)
    except backup.WrongPassphraseError:
        _fail("Wrong passphrase (or the archive is corrupted) -- could not decrypt the backup.")
    except backup.RestoreError as exc:
        _fail(str(exc))

    target_name = rename_to
    if not overwrite:
        candidate = target_name or opened.instance_name
        try:
            candidate_slug = sanitize_slug(candidate)
        except InvalidNameError as exc:
            _fail(str(exc))
        if get_instance(candidate_slug) is not None:
            click.echo(f"An instance named {candidate_slug!r} is already registered.")
            choice = click.prompt(
                "Rename the restored instance, overwrite the existing one, or abort?",
                type=click.Choice(["rename", "overwrite", "abort"]), default="rename",
            )
            if choice == "abort":
                _fail("Restore cancelled.")
            elif choice == "overwrite":
                overwrite = True
            else:
                target_name = click.prompt("New instance name")

    confirm = (lambda _msg: True) if assume_yes else click.confirm

    try:
        result = backup.restore_instance(
            opened, target_name=target_name, overwrite=overwrite, image=image, bring_up=bring_up, confirm=confirm,
        )
    except (NameCollisionError, InvalidNameError, RegistryError) as exc:
        _fail(str(exc))
    except lifecycle.LifecycleError as exc:
        _handle_lifecycle_error(exc)

    inst = result.instance
    click.echo(f"Instance {inst.name!r} restored from {archive_path} ({inst.mode} mode, runtime={inst.runtime}).")
    click.echo(f"  Data dir: {result.data_dir}")
    click.echo(f"  Web: {inst.public_url}")
    if result.health is not None:
        click.echo(f"  Health: {result.health.get('Health', {}).get('Status') or result.health.get('Status')}")
    elif bring_up:
        click.echo("  Instance registered but did not come up cleanly -- see the error above.")
    else:
        click.echo(f"  Not brought up yet. Run `job-squire start {inst.name}` when you're ready.")


# ── proxy ──────────────────────────────────────────────────────────────
# For a network-mode instance: generate its web/MCP nginx confs into an
# existing SWAG/nginx proxy and reload it, or -- if none is running --
# install a LinuxServer SWAG container first. Every actual decision lives
# in ops/proxy.py; this is a thin adapter, same as every other command here.
#
# `create` now offers this same flow automatically right after a
# network-mode instance comes up (see `_offer_proxy_setup` above) --
# bootstrap.sh hands off straight into `create`, so that's the only place
# an operator following the standard install path actually sees it happen.
# This standalone command still exists for re-running it later (declined
# the offer, `--skip-proxy-setup`, proxy topology changed, etc.).


@click.command(name="proxy", help="Provision a reverse proxy (existing SWAG/nginx, or install SWAG) "
                                   "for a network-mode instance.")
@click.argument("name")
@click.option("--container", "proxy_container", default=None,
              help="Name of an existing proxy container to use, instead of auto-detecting one by "
                   "name/image (e.g. a SWAG container not named 'swag').")
@click.option("--config-dir", "config_dir", type=click.Path(file_okay=False, path_type=Path), default=None,
              help="Manually specify the proxy's host config directory instead of auto-detecting one "
                   "(needed for a bare, non-containerized nginx install).")
@click.option("--network", default=proxy_ops.DEFAULT_PROXY_NETWORK, show_default=True,
              help="Shared Docker network the instance and a containerized proxy join for name resolution.")
@click.option("--no-install", "no_install", is_flag=True, default=False,
              help="Fail instead of installing SWAG if no existing reverse proxy is detected.")
@click.option("--timezone", "swag_timezone", default="Etc/UTC", show_default=True,
              help="TZ for a freshly installed SWAG container.")
@click.option("--url", "swag_url", default="",
              help="SWAG URL env var, if a fresh SWAG install is needed. Defaults to the instance's "
                   "own hostname (SWAG cannot finish booting with no URL at all). DNS/TLS validation "
                   "is `job-squire`'s own separate DNS/TLS setup, so this doesn't need to resolve yet.")
@click.option("--validation", "swag_validation", type=click.Choice(["http", "dns"]), default="http",
              show_default=True, help="SWAG VALIDATION env var, if a fresh SWAG install is needed.")
@click.option("--yes", "assume_yes", is_flag=True, default=False,
              help="Don't ask before installing SWAG if no reverse proxy is detected.")
@click.option("--pasta-host-addr", "pasta_host_addr", default=None,
              help="Only used if the detected/given proxy container runs in Podman's rootless pasta "
                   f"network mode (default {proxy_ops.DEFAULT_PASTA_HOST_LOOPBACK!r}): the address "
                   "that proxy's own pasta network options map to the host via --map-host-loopback. "
                   "A pasta-networked proxy has no bridge network to join, so confs route to the "
                   "instance's published host ports at this address instead -- see `job-squire proxy "
                   "--help`'s pasta note in the output after running this.")
def proxy_cmd(name, proxy_container, config_dir, network, no_install, swag_timezone, swag_url,
              swag_validation, assume_yes, pasta_host_addr):
    instance = _require_instance(name)
    if instance.mode != "network":
        _fail(
            f"Instance {name!r} is in {instance.mode!r} mode -- reverse-proxy provisioning only "
            f"applies to network-mode instances (local modes use loopback only)."
        )

    # --container ends up in a generated nginx conf's comment lines
    # (ops/proxy.py's render_web_conf); --url ends up in the SWAG compose
    # file's URL (render_swag_compose) if a fresh SWAG install is needed --
    # see the SEC-08 helpers above.
    if proxy_container:
        _reject_control_chars(proxy_container, "--container")
    if swag_url:
        swag_url = _validate_hostname(swag_url, "--url")
    # SEC-08 follow-up (2026-09-08 audit): --network is templated unquoted
    # into two YAML spots (render_compose_yaml's `{proxy_network}:` network
    # block, render_swag_compose's `- {network}` list item); --timezone
    # into render_swag_compose's double-quoted `TZ: "{timezone}"`.
    _reject_control_chars(network, "--network")
    _reject_yaml_unsafe(swag_timezone, "--timezone")

    confirm = (lambda _msg: True) if assume_yes else click.confirm
    # Path(instance.data_dir), not paths.instance_root(instance.name): same
    # reason as _print_mcp_config above -- an adopted instance's data_dir
    # doesn't necessarily live under the default per-user data root.
    root = Path(instance.data_dir)

    try:
        result = proxy_ops.provision_instance_proxy(
            instance, root=root, proxy_container=proxy_container, config_dir=config_dir,
            network=network, install_if_missing=not no_install, swag_timezone=swag_timezone,
            swag_url=swag_url, swag_validation=swag_validation, confirm=confirm,
            pasta_host_addr=pasta_host_addr,
        )
    except proxy_ops.ProxyError as exc:
        _fail(str(exc))

    click.echo(f"Reverse proxy provisioned for {instance.name!r} ({result.proxy.kind}).")
    if result.installed_swag:
        click.echo(f"  Installed a new SWAG container (config at {result.proxy.config_dir}).")
    if result.pasta_note:
        click.echo(f"  Note: {result.pasta_note}")
        click.echo(
            "  DNS/TLS validation isn't fully configured yet -- network mode is not considered "
            "configured without a working proxy in front of it."
        )
    click.echo(f"  Shared network: {result.network}")
    click.echo(f"  Web conf installed: {result.web_conf_path}")
    click.echo(f"  MCP conf installed: {result.mcp_conf_path}")
    click.echo("  Proxy reloaded.")


# ── dns ────────────────────────────────────────────────────────────────
# Both subcommands only ever configure the CLI's own SWAG
# install from `job-squire proxy NAME` (ops/dns.py's `_managed_swag_target`
# enforces this) -- everything else (Cloudflare Tunnel, other SWAG DNS
# plugins) is documented in docs/job-squire-cli.md, never wired here.
# `NAME` identifies the network-mode instance whose proxy is being
# configured, purely to reuse its recorded `runtime` the same way
# `proxy_cmd` does; SWAG itself is shared across every instance on that
# proxy, so this can be re-run for a different instance without redoing
# anything instance-specific.


@click.group(name="dns", help="Configure DNS/TLS validation for a network-mode instance's "
                               "CLI-installed SWAG proxy (DuckDNS automated, Cloudflare DNS-01 "
                               "semi-automated; run `job-squire proxy NAME` first).")
def dns_group():
    pass


def _require_network_instance(name: str) -> Instance:
    instance = _require_instance(name)
    if instance.mode != "network":
        _fail(
            f"Instance {name!r} is in {instance.mode!r} mode -- DNS/TLS provisioning only applies "
            f"to network-mode instances (local modes use loopback only and need no proxy)."
        )
    return instance


def _print_dns_result(result: dns_ops.DnsProvisionResult, *, runtime: str) -> None:
    click.echo(f"SWAG reconfigured for {result.mode} ({result.url}, SUBDOMAINS={result.subdomains!r}).")
    if result.cert.issued:
        click.echo("  Certificate issued -- the instance should now serve HTTPS through the proxy.")
    else:
        click.echo(
            "  Certificate not yet confirmed issued (or --no-wait was passed). Check "
            f"`{compose.runtime_binary(runtime)} logs {result.proxy.container_name}` for progress; "
            "DNS propagation and Let's Encrypt rate limits can both add delay."
        )


@dns_group.command(name="duckdns", help="Put the CLI-installed SWAG into DuckDNS validation mode "
                                         "and wait for Let's Encrypt to issue the certificate.")
@click.argument("name")
@click.option("--subdomain", required=True,
              help="Your registered DuckDNS name, e.g. 'castelo' for castelo.duckdns.org.")
@click.option("--token", prompt=True, hide_input=True, help="Your DuckDNS account token (from duckdns.org).")
@click.option("--wildcard/--main-only", default=True, show_default=True,
              help="Wildcard cert via DNS-01 (no inbound port needed) vs. the main subdomain only via "
                   "HTTP-01 (needs port 80 reachable from the internet). DuckDNS supports one or the "
                   "other from one SWAG config, never both at once.")
@click.option("--network", default=proxy_ops.DEFAULT_PROXY_NETWORK, show_default=True)
@click.option("--timezone", default="Etc/UTC", show_default=True)
@click.option("--no-wait", "no_wait", is_flag=True, default=False,
              help="Apply the configuration and return immediately instead of polling for the certificate.")
@click.option("--timeout", "timeout_seconds", default=300.0, show_default=True,
              help="Seconds to wait for the certificate before giving up (with --no-wait, ignored).")
def dns_duckdns_cmd(name, subdomain, token, wildcard, network, timezone, no_wait, timeout_seconds):
    instance = _require_network_instance(name)
    # subdomain ends up in the SWAG compose file's URL; token is templated
    # into a double-quoted DUCKDNSTOKEN YAML scalar there
    # (ops/proxy.py's render_swag_compose) -- see the SEC-08 helpers above.
    subdomain = _validate_hostname(subdomain, "--subdomain")
    token = _reject_yaml_unsafe(token, "--token")
    # SEC-08 follow-up (2026-09-08 audit): same --network/--timezone shape
    # as `job-squire proxy` -- see its comment above.
    _reject_control_chars(network, "--network")
    timezone = _reject_yaml_unsafe(timezone, "--timezone")
    try:
        result = dns_ops.configure_duckdns(
            subdomain=subdomain, token=token, wildcard=wildcard, runtime=instance.runtime,
            network=network, timezone=timezone, wait_for_cert=not no_wait, timeout_seconds=timeout_seconds,
        )
    except dns_ops.DnsError as exc:
        _fail(str(exc))
    _print_dns_result(result, runtime=instance.runtime)


@dns_group.command(name="cloudflare", help="Write the CLI-installed SWAG's Cloudflare DNS-01 "
                                            "configuration and issue a wildcard certificate.")
@click.argument("name")
@click.option("--domain", required=True, help="A domain you already own, managed on Cloudflare "
                                               "(e.g. 'example.com').")
@click.option("--token", "api_token", prompt=True, hide_input=True,
              help="A Cloudflare API token scoped to Zone:DNS:Edit for --domain.")
@click.option("--network", default=proxy_ops.DEFAULT_PROXY_NETWORK, show_default=True)
@click.option("--timezone", default="Etc/UTC", show_default=True)
@click.option("--no-wait", "no_wait", is_flag=True, default=False,
              help="Apply the configuration and return immediately instead of polling for the certificate.")
@click.option("--timeout", "timeout_seconds", default=300.0, show_default=True,
              help="Seconds to wait for the certificate before giving up (with --no-wait, ignored).")
def dns_cloudflare_cmd(name, domain, api_token, network, timezone, no_wait, timeout_seconds):
    instance = _require_network_instance(name)
    # domain ends up in the SWAG compose file's URL; api_token is written
    # unquoted into dns-conf/cloudflare.ini (ops/dns.py's
    # _write_cloudflare_credentials) -- see the SEC-08 helpers above.
    domain = _validate_hostname(domain, "--domain")
    api_token = _reject_yaml_unsafe(api_token, "--token")
    # SEC-08 follow-up (2026-09-08 audit): same --network/--timezone shape
    # as `job-squire proxy` -- see its comment above.
    _reject_control_chars(network, "--network")
    timezone = _reject_yaml_unsafe(timezone, "--timezone")
    try:
        result = dns_ops.configure_cloudflare(
            domain=domain, api_token=api_token, runtime=instance.runtime,
            network=network, timezone=timezone, wait_for_cert=not no_wait, timeout_seconds=timeout_seconds,
        )
    except dns_ops.DnsError as exc:
        _fail(str(exc))
    _print_dns_result(result, runtime=instance.runtime)


# ── tailscale ─────────────────────────────────────────────────────────
# Serve, never Funnel, in front of a
# *local*-mode instance's loopback ports -- see ops/tailscale.py's module
# docstring for why Instance.mode stays "local" throughout and where the
# on/off state actually lives (a per-instance tailscale.json manifest, not
# the registry).
#
# `enable` now also gets the instance ready first (`ensure_tailscale_ready`):
# install the Tailscale client with consent if it's missing, or walk
# through `tailscale up` if it's present but this device isn't logged into
# a tailnet -- mirroring how `create` gets a container runtime ready
# before ever calling `lifecycle.create_instance`. `remove`/`uninstall`
# below are the reverse: they offer to remove the client entirely once
# nothing job-squire manages needs it anymore, same shape as the SWAG
# proxy's own install/remove symmetry.


@click.group(name="tailscale", help="Front a local instance with Tailscale Serve for private "
                                     "remote access (never Funnel; the app stays on loopback).")
def tailscale_group():
    pass


@tailscale_group.command(name="enable", help="Turn on Tailscale Serve for a local instance's "
                                              "web and MCP ports.")
@click.argument("name")
@click.option("--web-port", type=click.Choice([str(p) for p in tailscale_ops.ALLOWED_SERVE_PORTS]),
              default=str(tailscale_ops.DEFAULT_WEB_SERVE_PORT), show_default=True,
              help="Tailnet HTTPS port Serve publishes the web app on.")
@click.option("--mcp-port", type=click.Choice([str(p) for p in tailscale_ops.ALLOWED_SERVE_PORTS]),
              default=str(tailscale_ops.DEFAULT_MCP_SERVE_PORT), show_default=True,
              help="Tailnet HTTPS port Serve publishes the MCP endpoint on.")
@click.option("--yes", "assume_yes", is_flag=True, default=False,
              help="Don't ask before installing the Tailscale client or running `tailscale up`.")
def tailscale_enable_cmd(name, web_port, mcp_port, assume_yes):
    instance = _require_instance(name)
    # Path(instance.data_dir), not paths.instance_root(instance.name): same
    # reason as _print_mcp_config above -- an adopted instance's data_dir
    # doesn't necessarily live under the default per-user data root.
    root = Path(instance.data_dir)

    # Check instance mode first -- Tailscale Serve only applies to local instances
    if instance.mode != "local":
        _fail(
            f"Instance {instance.name!r} is in {instance.mode!r} mode -- Tailscale Serve only applies "
            f"to local instances (it is a private remote-access path for a local "
            f"install, not a substitute for network mode's own reverse proxy)."
        )

    # A previous `enable` may have failed partway through -- tell the
    # operator up front that this is a resume, not a fresh run, rather than
    # letting it look like nothing happened until the final result line.
    try:
        existing_state = tailscale_ops.read_state(root)
    except tailscale_ops.TailscaleError:
        existing_state = None
    if existing_state is not None and existing_state.stage not in (
        tailscale_ops.STAGE_NONE, tailscale_ops.STAGE_DONE,
    ):
        click.echo(
            f"Resuming a previously incomplete Tailscale Serve setup for {instance.name!r} "
            f"(stage: {existing_state.stage} -- "
            f"{tailscale_ops.STAGE_DESCRIPTIONS.get(existing_state.stage, '')})"
        )
        if existing_state.last_error:
            click.echo(f"  Last failure ({existing_state.last_attempt_at}): {existing_state.last_error}")

    confirm = (lambda _msg: True) if assume_yes else click.confirm
    try:
        tailscale_ops.ensure_tailscale_ready(confirm=confirm)
    except tailscale_ops.TailscaleError as exc:
        _fail(str(exc))

    try:
        result = tailscale_ops.enable_tailscale_serve(
            instance, root=root, web_port=int(web_port), mcp_port=int(mcp_port),
        )
    except tailscale_ops.TailscaleError as exc:
        _fail(str(exc))

    click.echo(f"Tailscale Serve enabled for {instance.name!r}.")
    click.echo(f"  Web: {result.public_url}")
    click.echo(f"  MCP: {result.public_mcp_url}")
    if result.health is not None:
        click.echo(f"  Health: {result.health.get('Health', {}).get('Status') or result.health.get('Status')}")
    click.echo(f"  Note: {result.expected_warning}")
    click.echo(
        "  MCP over the tailnet: prefer OAuth (the default flow) now that this instance is "
        "reachable beyond this machine. The local static token still works but is refused unless "
        "explicitly opted in -- see `job-squire configure " + instance.name + " --allow-network`."
    )


@tailscale_group.command(name="disable", help="Turn off Tailscale Serve for an instance and "
                                               "revert it to loopback-only.")
@click.argument("name")
@click.option("--skip-client-cleanup", "skip_client_cleanup", is_flag=True, default=False,
              help="Don't offer to remove the Tailscale client itself, even if this was the last "
                   "instance using it and job-squire installed it.")
@click.option("--yes", "assume_yes", is_flag=True, default=False,
              help="Don't ask before removing the Tailscale client, if nothing else is using it "
                   "and job-squire is the one that installed it.")
def tailscale_disable_cmd(name, skip_client_cleanup, assume_yes):
    instance = _require_instance(name)
    root = Path(instance.data_dir)
    try:
        result = tailscale_ops.disable_tailscale_serve(instance, root=root)
    except tailscale_ops.TailscaleError as exc:
        _fail(str(exc))

    click.echo(f"Tailscale Serve disabled for {instance.name!r}.")
    click.echo(f"  Web: {result.public_url}")
    if result.health is not None:
        click.echo(f"  Health: {result.health.get('Health', {}).get('Status') or result.health.get('Status')}")

    # Serve is now off for this instance -- disable_tailscale_serve already
    # wrote enabled=False to its own tailscale.json before returning, so
    # `_any_other_instance_has_tailscale_enabled` (inside the helper below)
    # correctly sees this instance as no longer using it, same as if it had
    # been excluded by name.
    if not skip_client_cleanup:
        confirm = (lambda _msg: True) if assume_yes else click.confirm
        _offer_tailscale_client_removal_if_unused(confirm=confirm)


def _print_client_health(health: tailscale_ops.ClientHealth) -> None:
    click.echo("Tailscale client:")
    click.echo(f"  Installed: {'yes' if health.installed else 'no'}")
    if health.installed:
        click.echo(f"  Daemon reachable: {'yes' if health.daemon_reachable else 'no'}")
        if health.daemon_reachable:
            click.echo(f"  Backend state: {health.backend_state}")
            click.echo(f"  Online: {health.self_online}")
            click.echo(f"  DNS name: {health.dns_name or '(none)'}")
            click.echo(f"  MagicDNS enabled: {health.magicdns_enabled}")
            certs = health.https_certs_enabled
            click.echo(f"  HTTPS Certificates enabled: {certs if certs is not None else 'unknown (older tailscale client?)'}")
            op = health.operator_ok
            click.echo(f"  Operator permission ok: {op if op is not None else 'unknown'}")
    if health.detail:
        click.echo(f"  Note: {health.detail}")


@tailscale_group.command(name="status", help="Show Tailscale client health, and Serve status/progress "
                                              "for an instance if NAME is given.")
@click.argument("name", required=False)
def tailscale_status_cmd(name):
    _print_client_health(tailscale_ops.check_client_health())

    if not name:
        return

    instance = _require_instance(name)
    root = Path(instance.data_dir)
    try:
        state = tailscale_ops.read_state(root)
    except tailscale_ops.TailscaleError as exc:
        _fail(str(exc))

    click.echo()
    if state.stage == tailscale_ops.STAGE_NONE:
        click.echo(f"Tailscale Serve is not enabled for {instance.name!r}.")
        return

    if state.stage != tailscale_ops.STAGE_DONE:
        click.echo(f"Tailscale Serve setup for {instance.name!r} is INCOMPLETE (stage: {state.stage}).")
        click.echo(f"  {tailscale_ops.STAGE_DESCRIPTIONS.get(state.stage, '')}")
        if state.last_error:
            click.echo(f"  Last failure ({state.last_attempt_at}): {state.last_error}")
        click.echo(
            f"  Re-run `job-squire tailscale enable {instance.name}` to continue, or "
            f"`job-squire tailscale disable {instance.name}` to undo it and go back to loopback-only."
        )
        if state.hostname:
            click.echo(f"  Hostname: {state.hostname}")
        if state.web_port:
            click.echo(f"  Web port: {state.web_port}")
        if state.mcp_port:
            click.echo(f"  MCP port: {state.mcp_port}")
        return

    click.echo(f"Tailscale Serve is enabled for {instance.name!r} (since {state.enabled_at}).")
    click.echo(f"  Hostname: {state.hostname}")
    click.echo(f"  Web port: {state.web_port}")
    click.echo(f"  MCP port: {state.mcp_port}")


# ── ollama (docs/PLAN-ollama-assist.md) ─────────────────────────────────
# CLI side of "PLAN: Ollama Assist -- Capability Detection, Guided Install,
# Model Selection" (agreed 2026-07-12). `check` is the host-detection half
# (Section "Container Blindness" -- authoritative because it runs on the
# host, not inside the app's container); `setup` is the "CLI (automation
# with consent)" install flow. Every real decision lives in
# ops/ollama_assist.py; these are thin adapters, same as every other
# command in this file.


@click.group(name="ollama", help="Detect this machine's capacity for local AI via Ollama, and "
                                  "install/configure a recommended model for an instance.")
def ollama_group():
    pass


def _print_capabilities(caps: ollama_assist.HostCapabilities) -> None:
    click.echo(f"Detected at: {caps.detected_at}  (source: {caps.source})")
    click.echo(f"  OS: {caps.os}" + (" (Apple Silicon)" if caps.apple_silicon else ""))
    click.echo(f"  RAM: {caps.ram_gb} GB" if caps.ram_gb is not None else "  RAM: could not detect")
    click.echo(
        f"  CPU cores: {caps.cpu_cores}" if caps.cpu_cores is not None else "  CPU cores: could not detect"
    )
    if caps.gpu_vendor:
        vram = f", {caps.gpu_vram_gb} GB VRAM" if caps.gpu_vram_gb is not None else ""
        click.echo(f"  GPU: {caps.gpu_vendor}{vram}")
    else:
        click.echo("  GPU: none detected")
    click.echo(f"  Ollama installed: {'yes' if caps.ollama_installed else 'no'}")
    click.echo(f"  Ollama running: {'yes' if caps.ollama_running else 'no'}")


@ollama_group.command(name="check", help="Detect this machine's RAM/CPU/GPU and report which local-AI "
                                          "tier it falls into, with recommended models. Pass NAME to also "
                                          "write the result into that instance's data dir for the web app.")
@click.argument("name", required=False)
def ollama_check_cmd(name):
    caps = ollama_assist.detect_host_capabilities()
    _print_capabilities(caps)

    rec = ollama_assist.recommend(caps)
    click.echo()
    if rec is None:
        click.echo(ollama_assist.not_reasonable_message(caps))
    else:
        click.echo(f"Tier: {rec.tier}")
        click.echo(f"  {rec.description}")
        click.echo(f"  Recommended triage model:   {rec.triage_model}")
        click.echo(f"  Recommended analysis model: {rec.analysis_model}")
        click.echo(f"  Approx. combined download:  ~{rec.approx_download_gb:.0f} GB")

    if name:
        instance = _require_instance(name)
        # Path(instance.data_dir), not paths.instance_root(instance.name): same
        # reason as _print_mcp_config above.
        root = Path(instance.data_dir)
        path = ollama_assist.write_host_capabilities(root, caps)
        click.echo(f"\nWrote {path}")


@ollama_group.command(name="setup", help="Install Ollama if needed, pull the recommended models for this "
                                          "machine, and write the Ollama provider row into NAME's database. "
                                          "Review every step first with --dry-run.")
@click.argument("name")
@click.option("--base-url", default=None,
              help="Where NAME's container reaches Ollama. Default: "
                   f"{ollama_assist.OLLAMA_CONTAINER_HOST!r} (Ollama running natively on this same host -- "
                   "the compose file maps host.docker.internal for exactly this, on every platform). "
                   "'localhost' is never correct here -- that resolves to the container itself, not this "
                   "host. Only override this if Ollama is running on a different machine on your network.")
@click.option("--triage-model", default=None, help="Override the tier's recommended triage model (base tag, "
                                                    "e.g. 'qwen3:8b' -- the context-sized derived model is "
                                                    "computed from this, not pulled/used directly).")
@click.option("--analysis-model", default=None, help="Override the tier's recommended analysis model (base tag).")
@click.option("--num-ctx", type=int, default=None,
              help="Override the tier's recommended context window (tokens) baked into the derived model. "
                   "Default: the tier's own recommendation (8192 or 16384).")
@click.option("--rank", type=int, default=None,
              help="Provider chain rank (default: keep the existing row's rank, or append after the last).")
@click.option("--skip-pull", is_flag=True, default=False, help="Don't pull models (e.g. already pulled).")
@click.option("--skip-derive", is_flag=True, default=False,
              help="Don't create a context-sized derived model -- write the base tags as-is. Ollama's "
                   "OpenAI-compatible endpoint then uses its own default context window (2048 tokens), "
                   "which app/ai.py's capacity check will treat as unconfigured (no truncation guard).")
@click.option("--skip-test", is_flag=True, default=False, help="Don't run the end-to-end round-trip test.")
@click.option("--skip-enable-features", is_flag=True, default=False,
              help="Don't turn on the app's 'Automatic Features' toggle (ai_config.api_enabled). By default "
                   "setup enables it, so auto-triage/follow-up drafts/weekly review start running against "
                   "this provider chain immediately -- pass this to configure Ollama for manual/MCP-only "
                   "use instead, leaving that toggle exactly as it was.")
@click.option("--dry-run", is_flag=True, default=False, help="Print every step without changing anything.")
@click.option("--yes", "assume_yes", is_flag=True, default=False, help="Don't ask before installing Ollama.")
def ollama_setup_cmd(name, base_url, triage_model, analysis_model, num_ctx, rank, skip_pull, skip_derive,
                      skip_test, skip_enable_features, dry_run, assume_yes):
    instance = _require_instance(name)
    # Path(instance.data_dir), not paths.instance_root(instance.name): same
    # reason as _print_mcp_config above.
    root = Path(instance.data_dir)
    confirm = (lambda _msg: True) if assume_yes else click.confirm

    try:
        result = ollama_assist.run_setup(
            root, runtime=instance.runtime, container_name=derive_compose_project(instance.name),
            base_url=base_url, triage_model=triage_model, analysis_model=analysis_model,
            num_ctx=num_ctx, rank=rank, enable_automatic_features=not skip_enable_features,
            confirm=confirm, dry_run=dry_run, skip_pull=skip_pull,
            skip_derive=skip_derive, skip_test=skip_test,
        )
    except ollama_assist.OllamaAssistError as exc:
        _fail(str(exc))

    click.echo()
    _print_capabilities(result.capabilities)
    if result.recommendation is None:
        return  # run_setup already raised for "not reasonable" -- unreachable, kept defensive.
    click.echo(f"Tier: {result.tier}")

    if dry_run:
        click.echo("\nDry run only -- nothing was installed, pulled, or written.")
        return

    if result.host_capabilities_path:
        click.echo(f"\nWrote {result.host_capabilities_path}")
    if result.models_pulled:
        click.echo(f"Pulled: {', '.join(result.models_pulled)}")
    elif skip_pull:
        click.echo("Skipped pulling models (--skip-pull).")
    if result.models_derived:
        for base_tag, derived in result.models_derived.items():
            click.echo(f"Created {derived} (num_ctx={result.num_ctx}, from {base_tag})")
    elif skip_derive:
        click.echo(
            "Skipped creating context-sized models (--skip-derive) -- Ollama's own default context "
            "window (2048 tokens) applies; app/ai.py has no configured num_ctx to check prompts against."
        )
    if result.provider_configured:
        click.echo(f"Configured Ollama provider for {instance.name!r}: base_url={result.base_url}")
    if skip_enable_features:
        click.echo("Skipped enabling Automatic AI Features (--skip-enable-features).")
    elif result.automatic_features_enabled:
        click.echo("Enabled Automatic AI Features (auto-triage/follow-up drafts/weekly review can now run).")
    elif result.provider_configured:
        click.echo(
            "Warning: could not enable Automatic AI Features -- no ai_config row found yet. Run "
            "`job-squire start NAME` at least once, then re-run this command, or turn it on by hand "
            "in Settings."
        )
    if skip_test:
        click.echo("Skipped the round-trip test (--skip-test).")
    elif result.roundtrip_ok is True:
        click.echo(f"Round-trip test: ok (model replied: {result.roundtrip_detail!r})")
    elif result.roundtrip_ok is False:
        click.echo(f"Round-trip test: FAILED -- {result.roundtrip_detail}")


# ── registration ─────────────────────────────────────────────────────────


def register_ops_commands(group: click.Group) -> None:
    """Attach the flat deployment/lifecycle verbs directly onto `group`."""
    for command in (
        create, start, stop, restart, update, status, list_instances_cmd, remove, uninstall, configure,
        backup_cmd, restore_cmd, proxy_cmd,
    ):
        group.add_command(command)
    group.add_command(dns_group)
    group.add_command(tailscale_group)
    group.add_command(ollama_group)
