"""Setup-led native enrollment; discovery alone never grants issuance authority."""

from __future__ import annotations

from collections.abc import Callable
import os
import shlex
import uuid

from lib.config import SetupConfig
from lib.headscale.config import validate_headscale_settings
from lib.headscale.management import (
    administer, bind_management, certify_machine, enroll_machine, inspect_enrollment, inspect_status, manage_access, resolve_management,
)
from lib.headscale.reachability import check_reachability
from lib.headscale.registry import HeadscaleServer, list_servers, mutate_servers
from lib.headscale.transport import SSHBinding, _credential
from lib.ssh_enrollment import is_host_key_enrolled
from lib.ssh_utils import strict_ssh_transport
from lib.workspace import get_known_hosts_path


def automated_setup(config: SetupConfig) -> bool:
    return bool((config.headscale and config.headscale_name)
                or (config.tailscale and config.tailscale_tags))


def target_binding(config: SetupConfig, *, workspace: str | None = None) -> SSHBinding:
    if not config.ssh_key:
        raise ValueError("Automatic Headscale setup requires an explicit root SSH identity file")
    if config.host in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("Automatic Headscale setup requires a pinned remote target")
    return SSHBinding(config.host, os.path.abspath(os.path.expanduser(config.ssh_key)),
                      get_known_hosts_path(workspace))


def _credentials(binding: SSHBinding, *, require_pin: bool) -> None:
    os.close(_credential(binding.identity_file, private=True))
    if require_pin:
        os.close(_credential(binding.known_hosts_file, private=False))
        if not is_host_key_enrolled(binding.host, port=binding.port, known_hosts_path=binding.known_hosts_file):
            raise ValueError("Explicit SSH host pin is missing; enroll trust before setup")


def _hosting_record(config: SetupConfig, records: list[HeadscaleServer]) -> HeadscaleServer | None:
    own = next((r for r in records if r.id == config.headscale_registration_id), None)
    if any(r.id != config.headscale_registration_id and
           (r.name.casefold() == config.headscale_name.casefold()
            or r.url == "https://" + config.headscale_domain) for r in records):
        raise ValueError("Headscale registration collides with unknown ownership")
    if own and (own.origin != "managed" or own.url != "https://" + config.headscale_domain):
        raise ValueError("Managed Headscale endpoint or ownership changed")
    return own


def preflight_setup(config: SetupConfig, *, workspace: str | None = None) -> None:
    """Local admission before provisioning; never observe native state here."""
    validate_headscale_settings(config, complete=True)
    if not automated_setup(config):
        return
    target = (None if config.dry_run and not config.ssh_key
              else target_binding(config, workspace=workspace))
    journal = inspect_enrollment(workspace=workspace)
    if journal and journal["phase"] not in {"complete", "reconciled"}:
        raise ValueError("Reconcile retained enrollment before provisioning or setup")
    if config.headscale and config.headscale_dns_token_file and not config.dry_run:
        from lib.headscale.public_dns import PublicDNSError, check_access, public_names
        from lib.setup_common import read_headscale_dns_token

        # Report an unusable token or a conflicting record before any VM exists.
        try:
            check_access(read_headscale_dns_token(config.headscale_dns_token_file), public_names(config))
        except PublicDNSError as exc:
            raise ValueError(str(exc)) from None
    if config.headscale and config.headscale_name:
        desired = {"endpoint": "https://" + config.headscale_domain,
                   "ssh": target.to_dict() if target else None}
        retained = config.headscale_registration_binding
        if retained is not None and (retained["endpoint"] != desired["endpoint"]
                                     or (target and retained["ssh"] != desired["ssh"])):
            raise ValueError("Retained hosting endpoint or SSH authority changed")
        records = list_servers(workspace)
        if config.headscale_registration_id is None:
            # The control VM is being created again; its network is still saved here.
            config.headscale_registration_id = next(
                (r.id for r in records if r.origin == "managed" and r.url == desired["endpoint"]
                 and r.name.casefold() == config.headscale_name.casefold()), None)
        own = _hosting_record(config, records)
        if own:
            from lib.headscale.management import _bindings

            old = _bindings(workspace).get(own.id)
            if old and (old.endpoint != own.url or (target and old.ssh != target)):
                raise ValueError("Managed Headscale SSH authority changed. If the server moved, run "
                                 f"basaltw headscale-manage remove {shlex.quote(own.name)} first")
        if not config.dry_run and config.headscale_registration_id is None:
            config.headscale_registration_id = str(uuid.uuid4())
        if not config.dry_run:
            config.headscale_registration_binding = desired
    if config.tailscale and config.tailscale_tags:
        if not config.tailscale_server or not config.tailscale_server_id:
            raise ValueError("Automatic enrollment requires a resolved named saved network")
        authority = resolve_management(config.tailscale_server_id, workspace=workspace)
        if authority.endpoint != config.tailscale_login_server:
            raise ValueError("Management authority endpoint differs from selected network")
        if journal and target and journal["target"] == target.to_dict() and (
                journal["server_id"] != config.tailscale_server_id
                or journal["endpoint"] != config.tailscale_login_server
                or (journal["phase"] == "complete" and journal["tags"] != config.tailscale_tags)):
            raise ValueError("Retained target enrollment differs; explicit migration required")
        if not config.dry_run:
            _credentials(authority.ssh, require_pin=True)
    if not config.dry_run:
        _credentials(target, require_pin=not bool(config.hosted_node))


def print_setup_plan(config: SetupConfig) -> int:
    if config.build_on:
        from lib.builds.setup import validate_build_setup_selection

        validate_build_setup_selection(config, require_enrollment=False)
    print("[DRY RUN] Validate local Headscale selection and management authority")
    if config.hosted_node:
        print("  Provision or verify the guest once and enroll its SSH host pin")
    if config.tailscale and config.tailscale_tags:
        print("  Prepare native client only; preserve the desired profile")
        print("  Enroll once through existing management authority; verify native association")
        if _serves_https(config):
            print("  Install a public certificate if the control server issues them")
    print("  Apply final desired profile" + (" through the selected builder" if config.build_on else ""))
    if config.headscale and config.headscale_name:
        if config.headscale_dns:
            from lib.headscale.public_dns import public_names

            print(f"  Keep Cloudflare address records current for {', '.join(public_names(config))}")
        if config.headscale_certificates:
            print(f"  Issue public certificates for enrolled machines below {config.headscale_base_domain}")
        print("  Register managed server and verify explicit pinned root SSH management binding")
        if config.headscale_user:
            print(f"  Create {config.headscale_user} unless present")
        if config.headscale_access:
            print(f"  Apply the {config.headscale_access} access preset; keep a custom policy")
    print("  Complete requested power action and record its outcome")
    return 0


def run_setup(config: SetupConfig, *, apply_setup: Callable[..., int],
              apply_profile: Callable[[SetupConfig], int], workspace: str | None = None) -> int:
    """Run under the caller's setup-target lock; never retry uncertain stages."""
    preflight_setup(config, workspace=workspace)
    if config.dry_run:
        return print_setup_plan(config)
    target = target_binding(config, workspace=workspace)
    _credentials(target, require_pin=True)
    with strict_ssh_transport(target.host, identity_file=target.identity_file,
                              known_hosts_path=target.known_hosts_file, port=target.port):
        if config.tailscale and config.tailscale_tags:
            from lib.github_runner_config import PROFILE as GITHUB_RUNNER_PROFILE

            preparation = SetupConfig(
                host=config.host, username=config.username, system_type=config.system_type,
                machine_type=config.machine_type, ssh_key=config.ssh_key,
                tailscale=True, tailscale_login_server=config.tailscale_login_server,
                access_sources=config.access_sources, ssh_access_sources=config.ssh_access_sources,
                lan_access=config.lan_access,
            )
            preparation_options: dict[str, bool] = {"client_preparation": True}
            if (config.system_type == GITHUB_RUNNER_PROFILE
                    or config.enable_github_runner or config.disable_github_runner):
                preparation_options["upgrade_github_runner"] = True
            if config.is_build_server or config.disable_build_host:
                preparation_options["upgrade_build_host"] = True
            result = apply_setup(preparation, **preparation_options)
            if result:
                return result
            enrolled = enroll_machine(config.tailscale_server_id, target, config.tailscale_tags, workspace=workspace)
            if _serves_https(config):
                _certify(config, target, workspace=workspace)
        result = apply_profile(config)
        if result:
            return result
    if config.tailscale and config.tailscale_tags and not enrolled.get("already_enrolled"):
        _keep_backup(config.tailscale_server_id, config.tailscale_server, workspace=workspace)
    if config.headscale and config.headscale_name:
        # Network activation may have adopted a different, verified SSH host.
        target = target_binding(config, workspace=workspace)
        _credentials(target, require_pin=True)
        config.headscale_registration_binding = {"endpoint": "https://" + config.headscale_domain,
                                                 "ssh": target.to_dict()}
        def register(records):
            own = _hosting_record(config, records)
            candidate = HeadscaleServer(config.headscale_registration_id, config.headscale_name,
                "https://" + config.headscale_domain, "managed",
                "https://" + config.headscale_onboarding_domain if config.headscale_onboarding_domain else None)
            return [r for r in records if own is None or r.id != own.id] + [candidate], candidate

        selected = mutate_servers(workspace, register)
        bind_management(selected.id, target, workspace=workspace)
        _apply_initial_administration(config, selected.id, workspace=workspace)
        for check in check_reachability(selected.url, selected.onboarding_url, target.host):
            print(f"  {'✓' if check.ok else '⚠'} {check.message}")
        print(f"  Check again after router changes: basaltw headscale-manage check {shlex.quote(selected.name)}")
        _keep_backup(selected.id, selected.name, workspace=workspace)
    return 0


def _serves_https(config: SetupConfig) -> bool:
    """Whether people open this machine by name: its panel or a web interface."""
    return bool(config.web_panel_port and config.enable_ssl or config.web_interfaces)


def _certify(config: SetupConfig, target: SSHBinding, *, workspace: str | None) -> None:
    """Install a public certificate before the profile that serves it; never fail setup."""
    print("  Checking for a public certificate; a new one can take a minute")
    try:
        result = certify_machine(config.tailscale_server_id, target, config.tailscale_tags, workspace=workspace)
    except (OSError, RuntimeError, ValueError, KeyError):
        result = {"name": "this machine", "reason": "The control server did not answer; patch it first if it runs an earlier version"}
    if result["reason"] is None:
        print(f"  ✓ Public certificate for {result['name']}; its devices have nothing to install")
    elif result["reason"] == "disabled":
        print("  Devices must install this machine's certificate authority. To avoid that, patch the control server with "
              "--headscale-certificates, then repeat this command")
    else:
        print(f"  ⚠ No public certificate for {result['name']}: {result['reason']}. Its private certificate still works. "
              "Repeat this command to try again")


def _keep_backup(server_id: str, name: str | None, *, workspace: str | None) -> None:
    """Back up the network here when devices were added or the newest copy is old."""
    from lib.headscale.controller_backup import back_up, backup_is_current, restore_hint

    try:
        nodes = [node["id"] for node in administer(server_id, "nodes_list", {}, workspace=workspace)["nodes"]]
        hint = restore_hint(server_id, name or server_id, nodes, workspace=workspace)
        if hint:
            print(f"  ⚠ {hint}")
            return
        try:
            recorded = inspect_status(server_id, workspace=workspace)["backup"] is not None
        except (OSError, RuntimeError, ValueError):
            recorded = True  # A server set up by an earlier version cannot tell.
        if not recorded or not backup_is_current(server_id, nodes, workspace=workspace):
            print(f"  ✓ Network backed up to {back_up(server_id, workspace=workspace)}")
    except (OSError, RuntimeError, ValueError):
        print(f"  ⚠ The network was not backed up; run basaltw headscale-manage backup {shlex.quote(name or server_id)}")


def _apply_initial_administration(config: SetupConfig, server_id: str, *, workspace: str | None) -> None:
    """Carry out one-time people and access choices over the new binding."""
    if config.headscale_user:
        users = administer(server_id, "users_list", {}, workspace=workspace)["users"]
        if any(user["name"] == config.headscale_user for user in users):
            print(f"  ✓ Headscale user {config.headscale_user} already exists")
        else:
            administer(server_id, "users_create", {"name": config.headscale_user}, workspace=workspace)
            print(f"  ✓ Headscale user {config.headscale_user} created")
    if config.headscale_access:
        mode = manage_access(server_id, config.headscale_access, workspace=workspace)["mode"]
        print("  ⚠ Custom access policy kept" if mode == "custom" else f"  ✓ Access preset: {mode}")
