"""Сборка contact-harvester.zip без мусора (__pycache__, кэши pytest)."""

from __future__ import annotations

import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "contact-harvester.zip"
PREFIX = "contact-harvester"

FILES = [
    ROOT / "README.md",
    ROOT / ".env.example",
    ROOT / ".gitignore",
    ROOT / "pyproject.toml",
    ROOT / "scripts" / "tg_login.py",
    ROOT / "scripts" / "tg_qr_login.py",
    ROOT / "scripts" / "tg_folder_admin.py",
    ROOT / "scripts" / "tg_collect_folder.py",
    ROOT / "scripts" / "tg_folders.py",
    ROOT / "scripts" / "tg_bot_join.py",
    ROOT / "scripts" / "merge_db.py",
    ROOT / "scripts" / "report.py",
    ROOT / "scripts" / "reindex.py",
    ROOT / "scripts" / "inspect_contact.py",
    ROOT / "scripts" / "tg_last_code.ps1",
    ROOT / "scripts" / "env_set.py",
    ROOT / "scripts" / "vk_db_summary.py",
    ROOT / "scripts" / "purge_bots.py",
    ROOT / "scripts" / "tg_source_titles.py",
    ROOT / "scripts" / "bot_token_from_botfather.py",
    ROOT / "scripts" / "botfather_miniapp.py",
    ROOT / "scripts" / "bot_check.py",
    ROOT / "scripts" / "build_miniapp.py",
    ROOT / "scripts" / "serve_miniapp.py",
    ROOT / "scripts" / "make_miniapp_logo.py",
    ROOT / "scripts" / "check_prefixes.py",
    ROOT / "scripts" / "check_export.py",
    ROOT / "scripts" / "check_miniapp_csv.py",
    ROOT / "scripts" / "list_sources.py",
    ROOT / "scripts" / "dump_targets.py",
    ROOT / "scripts" / "stage_source.py",
    ROOT / "scripts" / "check_author_meta.py",
    ROOT / "scripts" / "show_item_meta.py",
    ROOT / "scripts" / "check_extra_columns.py",
    ROOT / "scripts" / "check_net.py",
    ROOT / "scripts" / "check_site.py",
    ROOT / "scripts" / "check_snapshot.py",
    ROOT / "scripts" / "start_tunnel.py",
    ROOT / "scripts" / "supervisor.py",
    ROOT / "scripts" / "bot_menu.py",
    ROOT / "scripts" / "setup_discovery.py",
    ROOT / "scripts" / "install_autostart.ps1",
    ROOT / "scripts" / "uninstall_autostart.ps1",
    ROOT / "scripts" / "open_firewall.ps1",
    ROOT / "miniapp" / "index.html",
    ROOT / "scripts" / "build_zip.py",
    ROOT / "scripts" / "verify_zip.py",
]
DIRS = [ROOT / "src", ROOT / "tests"]
SKIP_DIRS = {"__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache"}


def collect() -> list[Path]:
    out: list[Path] = list(FILES)
    for base in DIRS:
        for path in sorted(base.rglob("*")):
            if not path.is_file():
                continue
            if any(part in SKIP_DIRS for part in path.parts):
                continue
            if any(part.endswith(".egg-info") for part in path.parts):
                continue
            if path.suffix == ".pyc":
                continue
            out.append(path)
    return out


def main() -> int:
    files = collect()
    with zipfile.ZipFile(OUT, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in files:
            rel = path.relative_to(ROOT).as_posix()
            zf.write(path, f"{PREFIX}/{rel}")
    with zipfile.ZipFile(OUT) as zf:
        names = zf.namelist()
        bad = zf.testzip()
    print(f"файлов: {len(names)}, размер: {OUT.stat().st_size} байт, целостность: {bad or 'ок'}")
    for name in names:
        print(" ", name)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
