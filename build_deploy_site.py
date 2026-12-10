import argparse
import os
import re
import shutil
import uuid
from datetime import date
from html import escape
from pathlib import Path

from runtime_logging import get_logger
from runtime_paths import DATA_DIR
from site_renderer import render_site_from_data

logger = get_logger("build")
BASE_DIR = Path(__file__).resolve().parent
DEFAULT_OUTPUT_DIR = BASE_DIR / ".site"
COPY_ROOT_FILES = ("CNAME", "site.webmanifest")
APPLE_TOUCH_ICON_FALLBACKS = (
    "apple-touch-icon.png",
    "apple-touch-icon-precomposed.png",
    "apple-touch-icon-180x180.png",
)
COPY_ROOT_DIRS = ("assets",)
COPY_DATA_DIRS = ("flags",)


def _ensure_within_base(path):
    resolved = path.resolve()
    try:
        resolved.relative_to(BASE_DIR)
    except ValueError as exc:
        raise ValueError(f"Refusing to write outside repo root: {resolved}") from exc
    return resolved


def _prepare_output_dir(output_dir):
    output_dir = _ensure_within_base(output_dir)
    if output_dir.exists():
        shutil.rmtree(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / ".nojekyll").write_text("", encoding="utf-8")
    return output_dir


def _copy_file(src, dst):
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)


def _copy_tree(src_dir, dst_dir):
    if not src_dir.exists():
        return 0
    copied = 0
    for src in src_dir.rglob("*"):
        if src.is_dir():
            continue
        rel = src.relative_to(src_dir)
        _copy_file(src, dst_dir / rel)
        copied += 1
    return copied


def _copy_deploy_data(output_dir):
    src_root = DATA_DIR
    dst_root = output_dir / "data"
    if not src_root.exists():
        return 0

    copied = 0
    for dirname in COPY_DATA_DIRS:
        copied += _copy_tree(src_root / dirname, dst_root / dirname)
    return copied


def _build_site_contents(output_dir, render=None, match_archive=None, archive_verified_through=None):
    output_dir = _prepare_output_dir(output_dir)

    for filename in COPY_ROOT_FILES:
        src = BASE_DIR / filename
        if src.exists():
            _copy_file(src, output_dir / filename)

    apple_touch_icon = BASE_DIR / "assets" / "apple-touch-icon.png"
    if apple_touch_icon.exists():
        for filename in APPLE_TOUCH_ICON_FALLBACKS:
            _copy_file(apple_touch_icon, output_dir / filename)

    for dirname in COPY_ROOT_DIRS:
        _copy_tree(BASE_DIR / dirname, output_dir / dirname)

    _copy_deploy_data(output_dir)
    if render is None:
        render_site_from_data(DATA_DIR, output_dir)
    else:
        render(output_dir)
    if match_archive is not None:
        from points_archive import write_points_archive

        write_points_archive(match_archive, output_dir, archive_verified_through)
    return sum(1 for path in (output_dir / "data").rglob("*") if path.is_file())


def build_site(output_dir, *, render=None, match_archive=None, archive_verified_through=None):
    """Build completely off-path, then replace the deploy directory."""

    destination = _ensure_within_base(Path(output_dir))
    transaction_id = uuid.uuid4().hex
    staged = destination.with_name(f".{destination.name}.{transaction_id}.tmp")
    backup = destination.with_name(f".{destination.name}.{transaction_id}.backup")
    try:
        data_copied = _build_site_contents(staged, render, match_archive, archive_verified_through)
        if destination.exists():
            os.replace(destination, backup)
        try:
            os.replace(staged, destination)
        except BaseException:
            if backup.exists():
                os.replace(backup, destination)
            raise
        if backup.exists():
            try:
                shutil.rmtree(backup)
            except OSError as exc:
                logger.warning(f"Warning: deploy backup cleanup failed: {backup}: {exc}")
        print(f"Built deploy site at {destination} with {data_copied} data files.")
    finally:
        if staged.exists():
            shutil.rmtree(staged)


def configure_read_api(site_dir, api_base):
    """Opt a prepared preview into the read API without changing its data/code version."""
    from html_generator import _read_api_base

    previous = os.environ.get("WTARG_READ_API")
    try:
        os.environ["WTARG_READ_API"] = api_base
        value = _read_api_base()
    finally:
        if previous is None:
            os.environ.pop("WTARG_READ_API", None)
        else:
            os.environ["WTARG_READ_API"] = previous
    page = Path(site_dir) / "app.html"
    html = page.read_text(encoding="utf-8-sig")
    pattern = r'(<meta name="wtarg-api" content=")[^"]*(">)'
    html, count = re.subn(pattern, lambda match: match[1] + escape(value, quote=True) + match[2], html)
    if count != 1:
        raise ValueError("Prepared site must contain exactly one WTARG API configuration meta tag.")
    if value and value != "/":
        # The initial generated policy already contains an explicitly configured origin.
        html = html.replace("connect-src &#x27;self&#x27;", f"connect-src &#x27;self&#x27; {escape(value, quote=True)}")
    page.write_text(html, encoding="utf-8-sig")


def main():
    parser = argparse.ArgumentParser(description="Build a local site from the public Cloudflare release.")
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT_DIR), help="Output directory for the deploy site.")
    parser.add_argument("--wtarg-api", help="Opt into a read API origin, or '/' for the same-origin local preview.")
    parser.add_argument("--match-archive", type=Path, help="Use a local SQLite match archive in Points Breakdown.")
    parser.add_argument("--archive-verified-through", type=date.fromisoformat,
                        help="Latest ranking cutoff verified against the supplied archive.")
    args = parser.parse_args()
    if args.archive_verified_through and not args.match_archive:
        parser.error("--archive-verified-through requires --match-archive.")

    if args.wtarg_api is not None:
        os.environ["WTARG_READ_API"] = args.wtarg_api
    render = None
    if not os.environ.get("WTARG_DATA_DIR", "").strip():
        from cloudflare.public_website import render_public_site

        render = render_public_site
    build_site(Path(args.output), render=render, match_archive=args.match_archive,
               archive_verified_through=args.archive_verified_through)


if __name__ == "__main__":
    main()
