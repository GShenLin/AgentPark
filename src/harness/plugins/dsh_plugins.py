"""DeepSeek Harness (dsh) profile bundle and pnpm plugin manager."""
from __future__ import annotations

from pathlib import Path
import shutil
from typing import Any

from .contracts import (
    CliPluginCapabilities,
    CliPluginCatalog,
    CliPluginItem,
    CliPluginOperationResult,
    PluginAction,
    require_nonempty_target,
    run_plugin_command,
    strip_ansi,
)
from .dsh_catalog import (
    dsh_home_dir,
    dsh_package_dirs,
    list_profiles,
    load_official_bundles_metadata,
    normalize_profile,
    package_dir_from_name,
    pick_localized,
    platform_support,
    read_bundle_package_meta,
    read_dsh_version,
    read_profile_manifest,
    template_bundles,
    write_profile_manifest,
)


class DeepSeekHarnessPluginManager:
    harness_id = "deepseek_harness"

    def list_plugins(
        self,
        argv: list[str],
        env: dict[str, str],
        *,
        profile: str = "",
        locale: str = "",
    ) -> CliPluginCatalog:
        active_profile = normalize_profile(profile)
        home = dsh_home_dir(env)
        dsh_root, dsh_node_modules = dsh_package_dirs(argv)
        dsh_version = read_dsh_version(dsh_root)
        catalog_meta, warnings = load_official_bundles_metadata(dsh_node_modules, env)
        default_bundles = template_bundles(catalog_meta, active_profile)
        profile_dir = home / "profiles" / active_profile
        manifest = read_profile_manifest(profile_dir, default_bundles)

        dsh_section = manifest.get("dsh") if isinstance(manifest.get("dsh"), dict) else {}
        profile_section = dsh_section.get("profile") if isinstance(dsh_section.get("profile"), dict) else {}
        selected_bundles = [
            str(b) for b in profile_section.get("bundles", default_bundles)
            if isinstance(b, str) and b.strip()
        ]
        selected_set = set(selected_bundles)
        raw_deps = manifest.get("dependencies")
        dependencies: dict[str, str] = {
            str(k): str(v) for k, v in raw_deps.items() if isinstance(k, str)
        } if isinstance(raw_deps, dict) else {}

        hidden_set = {
            str(item) for item in catalog_meta.get("hiddenBundles", [])
            if isinstance(item, str)
        } | set(default_bundles)
        optional_bundles = [
            str(item) for item in catalog_meta.get("optionalBundles", [])
            if isinstance(item, str)
        ]
        on_demand_bundles = [
            str(item) for item in catalog_meta.get("onDemandBundles", [])
            if isinstance(item, str)
        ]
        on_demand_meta: dict[str, dict[str, Any]] = {
            entry["packageName"]: entry
            for entry in catalog_meta.get("officialOnDemandCatalog", [])
            if isinstance(entry, dict) and isinstance(entry.get("packageName"), str)
        }

        items: list[CliPluginItem] = []
        seen: set[str] = set()

        for pkg_name, dep_spec in sorted(dependencies.items()):
            if pkg_name in optional_bundles or pkg_name in on_demand_bundles:
                continue
            seen.add(pkg_name)
            pkg_meta = read_bundle_package_meta(
                package_dir_from_name(profile_dir / "node_modules", pkg_name),
                locale,
            )
            supported, platform_note = platform_support(pkg_meta.get("platforms", []))
            items.append(CliPluginItem(
                id=pkg_name,
                name=pkg_meta.get("name") or pkg_name,
                version=pkg_meta.get("version") or dep_spec,
                description=pkg_meta.get("description", ""),
                source="external",
                installed=True,
                enabled=pkg_name in selected_set,
                removable=True,
                toggleable=True,
                updatable=True,
                supported_platform=supported,
                platform_note=platform_note,
                path=pkg_meta.get("path", ""),
            ))

        for pkg_name in optional_bundles:
            if pkg_name in hidden_set and pkg_name not in selected_set:
                continue
            seen.add(pkg_name)
            pkg_meta = (
                read_bundle_package_meta(package_dir_from_name(dsh_node_modules, pkg_name), locale)
                if dsh_node_modules is not None else {}
            )
            supported, platform_note = platform_support(pkg_meta.get("platforms", []))
            items.append(CliPluginItem(
                id=pkg_name,
                name=pkg_meta.get("name") or pkg_name,
                version=pkg_meta.get("version") or dsh_version,
                description=pkg_meta.get("description", ""),
                source="official",
                installed=True,
                enabled=pkg_name in selected_set,
                removable=False,
                toggleable=True,
                updatable=False,
                supported_platform=supported,
                platform_note=platform_note,
                path=pkg_meta.get("path", ""),
            ))

        for pkg_name in on_demand_bundles:
            if pkg_name in seen:
                continue
            seen.add(pkg_name)
            installed = pkg_name in dependencies
            pkg_meta = (
                read_bundle_package_meta(package_dir_from_name(profile_dir / "node_modules", pkg_name), locale)
                if installed else {}
            )
            catalog_entry = on_demand_meta.get(pkg_name, {})
            entry_meta = catalog_entry.get("meta") if isinstance(catalog_entry.get("meta"), dict) else {}
            title = pkg_meta.get("name") or pick_localized(entry_meta.get("title"), locale) or pkg_name
            desc = pkg_meta.get("description") or pick_localized(entry_meta.get("description"), locale)
            platforms = pkg_meta.get("platforms", [])
            if not platforms and isinstance(catalog_entry.get("platforms"), list):
                platforms = [str(p) for p in catalog_entry["platforms"] if isinstance(p, str)]
            supported, platform_note = platform_support(platforms)
            install_spec = f"{pkg_name}@{dsh_version}" if dsh_version else pkg_name
            items.append(CliPluginItem(
                id=pkg_name,
                name=title,
                version=pkg_meta.get("version") or dependencies.get(pkg_name, dsh_version),
                description=desc,
                source="official-on-demand",
                installed=installed,
                enabled=installed and (pkg_name in selected_set),
                removable=installed,
                toggleable=installed,
                updatable=False,
                installable=not installed,
                install_spec=install_spec,
                supported_platform=supported,
                platform_note=platform_note,
                path=pkg_meta.get("path", ""),
            ))

        items.sort(key=lambda item: (
            0 if item.enabled else (1 if item.installed else 2),
            0 if item.source == "external" else 1,
            item.name.lower(),
        ))

        env_path = env.get("PATH") or env.get("Path")
        if not shutil.which("pnpm", path=env_path):
            warnings.append("pnpm was not found on PATH; installing or removing external DSH npm/git plugins requires pnpm.")

        return CliPluginCatalog(
            harness_id=self.harness_id,
            supported=True,
            capabilities=CliPluginCapabilities(
                can_install=True,
                can_uninstall=True,
                can_toggle=True,
                can_update=True,
                install_placeholder="@scope/dsh-plugin or git URL",
                profiles=list_profiles(home),
                active_profile=active_profile,
            ),
            plugins=items,
            warnings=warnings,
        )

    def operate(
        self,
        argv: list[str],
        env: dict[str, str],
        action: PluginAction,
        target: str,
        *,
        profile: str = "",
        locale: str = "",
    ) -> CliPluginOperationResult:
        active_profile = normalize_profile(profile)
        cleaned_target = require_nonempty_target(target, "DSH plugin package")
        home = dsh_home_dir(env)
        _, dsh_node_modules = dsh_package_dirs(argv)
        catalog_meta, _ = load_official_bundles_metadata(dsh_node_modules, env)
        default_bundles = template_bundles(catalog_meta, active_profile)
        profile_dir = home / "profiles" / active_profile

        if action in {"enable", "disable"}:
            output = self._toggle_bundle(
                profile_dir,
                default_bundles,
                dsh_node_modules,
                cleaned_target,
                enabled=(action == "enable"),
                locale=locale,
            )
        elif action == "install":
            stdout, stderr = run_plugin_command(
                [*argv, "plugin", "--profile", active_profile, "add", cleaned_target],
                env=env,
                timeout=300.0,
            )
            output = strip_ansi((stdout + "\n" + stderr).strip())
        elif action == "uninstall":
            self._remove_from_bundles_if_present(profile_dir, default_bundles, cleaned_target)
            stdout, stderr = run_plugin_command(
                [*argv, "plugin", "--profile", active_profile, "remove", cleaned_target],
                env=env,
                timeout=180.0,
            )
            output = strip_ansi((stdout + "\n" + stderr).strip())
        elif action == "update":
            stdout, stderr = run_plugin_command(
                [*argv, "plugin", "--profile", active_profile, "update", cleaned_target],
                env=env,
                timeout=300.0,
            )
            output = strip_ansi((stdout + "\n" + stderr).strip())
        else:
            raise ValueError(f"Unsupported DSH plugin action: {action}")

        catalog = self.list_plugins(argv, env, profile=active_profile, locale=locale)
        return CliPluginOperationResult(
            harness_id=self.harness_id,
            action=action,
            target=cleaned_target,
            output=output,
            restart_required=True,
            catalog=catalog,
        )

    def _toggle_bundle(
        self,
        profile_dir: Path,
        default_bundles: list[str],
        dsh_node_modules: Path | None,
        bundle_name: str,
        *,
        enabled: bool,
        locale: str,
    ) -> str:
        manifest = read_profile_manifest(profile_dir, default_bundles)
        dsh_section = manifest.setdefault("dsh", {})
        if not isinstance(dsh_section, dict):
            dsh_section = {}
            manifest["dsh"] = dsh_section
        profile_section = dsh_section.setdefault("profile", {})
        if not isinstance(profile_section, dict):
            profile_section = {}
            dsh_section["profile"] = profile_section
        bundles = [
            str(item) for item in profile_section.get("bundles", default_bundles)
            if isinstance(item, str) and item.strip()
        ]
        if enabled:
            pkg_meta = read_bundle_package_meta(
                package_dir_from_name(profile_dir / "node_modules", bundle_name),
                locale,
            )
            if not pkg_meta and dsh_node_modules is not None:
                pkg_meta = read_bundle_package_meta(
                    package_dir_from_name(dsh_node_modules, bundle_name),
                    locale,
                )
            supported, platform_note = platform_support(pkg_meta.get("platforms", []))
            if not supported:
                raise ValueError(f"{bundle_name} is not supported on this platform. {platform_note}")
            if bundle_name not in bundles:
                bundles.append(bundle_name)
        else:
            bundles = [item for item in bundles if item != bundle_name]
        profile_section["bundles"] = bundles
        write_profile_manifest(profile_dir, manifest)
        state_word = "Enabled" if enabled else "Disabled"
        return f"{state_word} {bundle_name} in DSH profile '{profile_dir.name}'."

    def _remove_from_bundles_if_present(
        self,
        profile_dir: Path,
        default_bundles: list[str],
        bundle_name: str,
    ) -> None:
        manifest_path = profile_dir / "package.json"
        if not manifest_path.is_file():
            return
        manifest = read_profile_manifest(profile_dir, default_bundles)
        dsh_section = manifest.get("dsh")
        profile_section = dsh_section.get("profile") if isinstance(dsh_section, dict) else None
        if isinstance(profile_section, dict) and isinstance(profile_section.get("bundles"), list):
            next_bundles = [item for item in profile_section["bundles"] if item != bundle_name]
            if len(next_bundles) != len(profile_section["bundles"]):
                profile_section["bundles"] = next_bundles
                write_profile_manifest(profile_dir, manifest)
