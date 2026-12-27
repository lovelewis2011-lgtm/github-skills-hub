#!/usr/bin/env python3
"""
GitHub Skills Hub - Skill Downloader & Auto-Categorizer

Zero-dependency Python 3 CLI for downloading Agent / Antigravity / Claude skills
from GitHub repositories (or local folders), automatically classifying them by
domain using SKILL.md metadata, and generating catalog.json + README.md.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


REPO_ROOT = Path(__file__).resolve().parent.parent
CATEGORIES_FILE = REPO_ROOT / "categories.json"
SKILLS_DIR = REPO_ROOT / "skills"
INBOX_DIR = REPO_ROOT / "inbox"
CATALOG_FILE = REPO_ROOT / "catalog.json"
SOURCES_FILE = REPO_ROOT / "sources.json"
README_FILE = REPO_ROOT / "README.md"

SKIP_DIRS = {".git", ".github", "node_modules", "__pycache__", ".venv", "venv"}


def utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path: Path, data: Any) -> None:
    with path.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")


def load_categories() -> dict[str, Any]:
    if not CATEGORIES_FILE.exists():
        raise FileNotFoundError(f"Missing categories config: {CATEGORIES_FILE}")
    return load_json(CATEGORIES_FILE, {})


def ensure_category_dirs(config: dict[str, Any]) -> None:
    SKILLS_DIR.mkdir(parents=True, exist_ok=True)
    INBOX_DIR.mkdir(parents=True, exist_ok=True)
    for cat in config.get("categories", []):
        cat_dir = SKILLS_DIR / cat["slug"]
        cat_dir.mkdir(parents=True, exist_ok=True)
        gitkeep = cat_dir / ".gitkeep"
        has_skills = any(
            p.is_dir() and (p / "SKILL.md").exists() for p in cat_dir.iterdir()
        )
        if not has_skills and not gitkeep.exists():
            gitkeep.write_text("", encoding="utf-8")
        elif has_skills and gitkeep.exists():
            gitkeep.unlink()


def sanitize_slug(name: str) -> str:
    slug = name.strip().lower()
    slug = re.sub(r"[^a-z0-9._-]+", "-", slug)
    slug = slug.strip("-._")
    return slug or "unnamed-skill"


def parse_skill_md(skill_md: Path) -> dict[str, Any]:
    """Parse YAML frontmatter and body excerpt from SKILL.md without external libs."""
    raw = skill_md.read_text(encoding="utf-8", errors="replace")
    meta: dict[str, Any] = {}
    body = raw

    if raw.startswith("---"):
        lines = raw.splitlines()
        end_idx = None
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                end_idx = i
                break
        if end_idx is not None:
            fm_lines = lines[1:end_idx]
            body = "\n".join(lines[end_idx + 1 :]).strip()
            meta = _parse_simple_yaml(fm_lines)

    name = str(meta.get("name") or skill_md.parent.name).strip()
    description = str(meta.get("description") or "").strip()
    if not description:
        # Fallback: first non-heading non-empty paragraph from body
        for para in body.split("\n\n"):
            cleaned = para.strip()
            if cleaned and not cleaned.startswith("#"):
                description = re.sub(r"\s+", " ", cleaned)[:240]
                break

    raw_tags = meta.get("tags", [])
    if isinstance(raw_tags, str):
        tags = [t.strip() for t in raw_tags.split(",") if t.strip()]
    elif isinstance(raw_tags, list):
        tags = [str(t).strip() for t in raw_tags if str(t).strip()]
    else:
        tags = []

    return {
        "name": name,
        "slug": sanitize_slug(name),
        "description": description,
        "license": str(meta.get("license") or "").strip(),
        "explicit_category": str(meta.get("category") or "").strip(),
        "tags": tags,
        "body_excerpt": body[:2000],
    }


def _strip_quotes(val: str) -> str:
    val = val.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
        return val[1:-1]
    return val


def _parse_simple_yaml(lines: list[str]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        if not line.strip() or line.lstrip().startswith("#"):
            i += 1
            continue
        match = re.match(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$", line)
        if not match:
            i += 1
            continue
        key, val = match.group(1), match.group(2).strip()

        if val in {">", "|", ">-", "|-"}:
            block_lines: list[str] = []
            i += 1
            while i < n and (lines[i].startswith(" ") or lines[i].startswith("\t") or not lines[i].strip()):
                block_lines.append(lines[i].strip())
                i += 1
            joiner = " " if val.startswith(">") else "\n"
            result[key] = joiner.join(b for b in block_lines if b).strip()
            continue

        if val == "":
            # Might be a YAML list on following lines
            items: list[str] = []
            j = i + 1
            while j < n and re.match(r"^\s+-\s+(.*)$", lines[j]):
                item_m = re.match(r"^\s+-\s+(.*)$", lines[j])
                if item_m:
                    items.append(_strip_quotes(item_m.group(1)))
                j += 1
            if items:
                result[key] = items
                i = j
            else:
                result[key] = ""
                i += 1
            continue

        if val.startswith("[") and val.endswith("]"):
            inner = val[1:-1].strip()
            result[key] = [_strip_quotes(x) for x in inner.split(",") if x.strip()]
            i += 1
            continue

        result[key] = _strip_quotes(val)
        i += 1

    return result


def _keyword_matches(keyword: str, text: str) -> bool:
    kw = keyword.strip().lower()
    if not kw or not text:
        return False
    # Use word boundaries for ASCII alphanumeric/hyphen keywords so short terms like
    # "ai", "ui", "pd", "css", "sql" don't falsely match inside other English words.
    if re.fullmatch(r"[a-z0-9][a-z0-9._/+-]*", kw):
        pattern = r"(?<![a-z0-9])" + re.escape(kw) + r"(?![a-z0-9])"
        return re.search(pattern, text) is not None
    return kw in text


def classify_skill(parsed: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    """Return classification result: category, score, matched_keywords, secondary_categories, reason."""
    valid_slugs = {c["slug"] for c in config.get("categories", [])}
    default_cat = config.get("default_category", "uncategorized")
    overrides = config.get("overrides", {})

    skill_name = parsed["name"]
    skill_slug = parsed["slug"]

    # 1. Manual override in categories.json
    for key in (skill_name, skill_slug):
        if key in overrides and overrides[key] in valid_slugs:
            return {
                "category": overrides[key],
                "score": 999,
                "matched_keywords": [],
                "secondary_categories": [],
                "reason": "manual-override",
            }

    # 2. Explicit category in SKILL.md frontmatter
    explicit = parsed.get("explicit_category", "")
    if explicit and explicit in valid_slugs:
        return {
            "category": explicit,
            "score": 500,
            "matched_keywords": [],
            "secondary_categories": [],
            "reason": "frontmatter-category",
        }

    # 3. Weighted keyword scoring
    name_text = skill_name.lower()
    desc_text = (parsed.get("description", "") + " " + " ".join(parsed.get("tags", []))).lower()
    body_text = parsed.get("body_excerpt", "").lower()

    scores: list[tuple[int, int, str, list[str]]] = []
    for idx, cat in enumerate(config.get("categories", [])):
        slug = cat["slug"]
        if slug == default_cat:
            continue
        total_score = 0
        matched: list[str] = []
        for kw in cat.get("keywords", []):
            kw_score = 0
            if _keyword_matches(kw, name_text):
                kw_score += 4
            if _keyword_matches(kw, desc_text):
                kw_score += 3
            if _keyword_matches(kw, body_text):
                kw_score += 1
            if kw_score > 0:
                total_score += kw_score
                matched.append(kw)
        if total_score > 0:
            scores.append((total_score, -idx, slug, matched))

    if not scores:
        return {
            "category": default_cat,
            "score": 0,
            "matched_keywords": [],
            "secondary_categories": [],
            "reason": "fallback-default",
        }

    scores.sort(reverse=True)
    best_score, _, best_slug, best_keywords = scores[0]
    secondary = [slug for sc, _, slug, _ in scores[1:3] if sc >= 4]

    return {
        "category": best_slug,
        "score": best_score,
        "matched_keywords": best_keywords[:8],
        "secondary_categories": secondary,
        "reason": "keyword-auto",
    }


def parse_github_target(target: str) -> dict[str, str]:
    """Parse GitHub URL or owner/repo shorthand into clone_url, repo, branch, subpath."""
    target = target.strip()

    # Shorthand: owner/repo or owner/repo/path/to/dir
    if not target.startswith(("http://", "https://", "git@")):
        parts = [p for p in target.strip("/").split("/") if p]
        if len(parts) < 2:
            raise ValueError(f"Invalid GitHub target: {target!r}. Expected 'owner/repo' or full GitHub URL.")
        owner, repo = parts[0], parts[1].removesuffix(".git")
        subpath = "/".join(parts[2:])
        return {
            "repo": f"{owner}/{repo}",
            "clone_url": f"https://github.com/{owner}/{repo}.git",
            "web_url": f"https://github.com/{owner}/{repo}",
            "branch": "",
            "subpath": subpath,
        }

    parsed = urlparse(target)
    if parsed.netloc not in {"github.com", "www.github.com"}:
        raise ValueError(f"Only github.com URLs are supported, got: {parsed.netloc}")

    parts = [p for p in parsed.path.strip("/").split("/") if p]
    if len(parts) < 2:
        raise ValueError(f"Could not extract owner/repo from URL: {target}")

    owner = parts[0]
    repo = parts[1].removesuffix(".git")
    branch = ""
    subpath = ""

    if len(parts) >= 4 and parts[2] in {"tree", "blob"}:
        branch = parts[3]
        rest = parts[4:]
        if parts[2] == "blob" and rest and rest[-1].lower() == "skill.md":
            rest = rest[:-1]
        subpath = "/".join(rest)

    return {
        "repo": f"{owner}/{repo}",
        "clone_url": f"https://github.com/{owner}/{repo}.git",
        "web_url": f"https://github.com/{owner}/{repo}",
        "branch": branch,
        "subpath": subpath,
    }


def discover_skill_dirs(root: Path) -> list[Path]:
    """Find all directories containing SKILL.md under root."""
    found: list[Path] = []
    if not root.exists():
        return found
    if root.is_file() and root.name == "SKILL.md":
        return [root.parent]

    for current, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith(".git"))
        if "SKILL.md" in files:
            found.append(Path(current))
            # Do not descend into a skill's own subfolders looking for nested skills
            # unless the root itself is a repo root containing a 'skills' directory.
            if Path(current) != root:
                dirs[:] = []
    return found


def copy_skill_dir(src: Path, dst: Path, overwrite: bool = False) -> bool:
    if dst.exists():
        if not overwrite:
            return False
        shutil.rmtree(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)

    def _ignore(_directory: str, names: list[str]) -> set[str]:
        return {n for n in names if n in SKIP_DIRS}

    shutil.copytree(src, dst, ignore=_ignore)
    return True


def count_files(directory: Path) -> int:
    total = 0
    for _, dirs, files in os.walk(directory):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        total += len(files)
    return total


def find_existing_skill_location(skill_slug: str) -> Path | None:
    if not SKILLS_DIR.exists():
        return None
    for cat_dir in SKILLS_DIR.iterdir():
        if cat_dir.is_dir():
            candidate = cat_dir / skill_slug
            if candidate.is_dir() and (candidate / "SKILL.md").exists():
                return candidate
    return None


def cmd_download(args: argparse.Namespace) -> int:
    config = load_categories()
    ensure_category_dirs(config)
    sources = load_json(SOURCES_FILE, {})
    valid_slugs = {c["slug"] for c in config.get("categories", [])}

    if args.category and args.category not in valid_slugs:
        print(f"Error: unknown category '{args.category}'. Valid: {', '.join(sorted(valid_slugs))}", file=sys.stderr)
        return 1

    info = parse_github_target(args.target)
    print(f"Fetching from GitHub: {info['repo']}" + (f" ({info['subpath']})" if info["subpath"] else ""))

    with tempfile.TemporaryDirectory(prefix="skill-dl-") as tmp:
        clone_dir = Path(tmp) / "repo"
        cmd = ["git", "clone", "--depth", "1"]
        if info["branch"]:
            cmd += ["--branch", info["branch"]]
        cmd += [info["clone_url"], str(clone_dir)]

        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0 and info["branch"]:
            # Retry without explicit branch (handles branches with slashes or moved defaults)
            proc = subprocess.run(
                ["git", "clone", "--depth", "1", info["clone_url"], str(clone_dir)],
                capture_output=True,
                text=True,
            )
        if proc.returncode != 0:
            print(f"Error cloning {info['clone_url']}:\n{proc.stderr.strip()}", file=sys.stderr)
            return 1

        commit_proc = subprocess.run(
            ["git", "-C", str(clone_dir), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
        )
        commit_sha = commit_proc.stdout.strip() if commit_proc.returncode == 0 else ""

        search_root = clone_dir / info["subpath"] if info["subpath"] else clone_dir
        if not search_root.exists():
            print(f"Error: subpath '{info['subpath']}' not found in {info['repo']}", file=sys.stderr)
            return 1

        skill_dirs = discover_skill_dirs(search_root)
        if not skill_dirs:
            print(f"No SKILL.md found in {args.target}", file=sys.stderr)
            return 1

        imported = 0
        seen_slugs: set[str] = set()
        for sdir in skill_dirs:
            parsed = parse_skill_md(sdir / "SKILL.md")
            skill_slug = parsed["slug"]
            if sdir == clone_dir and skill_slug == "repo":
                skill_slug = sanitize_slug(info["repo"].split("/")[-1])
            if skill_slug in seen_slugs:
                continue
            seen_slugs.add(skill_slug)

            if args.category:
                target_cat = args.category
                reason = "cli-category"
            else:
                cls = classify_skill(parsed, config)
                target_cat = cls["category"]
                reason = cls["reason"]

            rel_source_path = str(sdir.relative_to(clone_dir)) if sdir != clone_dir else "."
            dst = SKILLS_DIR / target_cat / skill_slug
            existing = find_existing_skill_location(skill_slug)

            if args.dry_run:
                print(f"[DRY-RUN] {skill_slug} -> skills/{target_cat}/{skill_slug} ({reason})")
                imported += 1
                continue

            if existing and existing != dst:
                if args.overwrite:
                    shutil.rmtree(existing)
                else:
                    print(f"[SKIP] {skill_slug} already exists at {existing.relative_to(REPO_ROOT)} (use --overwrite)")
                    continue

            copied = copy_skill_dir(sdir, dst, overwrite=args.overwrite)
            if not copied:
                print(f"[SKIP] {skill_slug} already exists at {dst.relative_to(REPO_ROOT)} (use --overwrite)")
                continue

            source_url = (
                f"{info['web_url']}/tree/{info['branch'] or 'HEAD'}/{rel_source_path}"
                if rel_source_path != "."
                else info["web_url"]
            )
            sources[skill_slug] = {
                "source_type": "github",
                "repo": info["repo"],
                "url": source_url,
                "subpath": rel_source_path,
                "commit": commit_sha,
                "imported_at": utc_now_iso(),
            }
            print(f"[OK] {skill_slug} -> skills/{target_cat}/{skill_slug} ({reason})")
            imported += 1

        if not args.dry_run:
            save_json(SOURCES_FILE, sources)
            rebuild_catalog_and_readme(config)
            print(f"\nDone! Imported {imported} skill(s) and updated catalog.json + README.md.")

    return 0


def cmd_import_local(args: argparse.Namespace) -> int:
    config = load_categories()
    ensure_category_dirs(config)
    sources = load_json(SOURCES_FILE, {})
    valid_slugs = {c["slug"] for c in config.get("categories", [])}

    if args.category and args.category not in valid_slugs:
        print(f"Error: unknown category '{args.category}'.", file=sys.stderr)
        return 1

    src_path = Path(args.path).expanduser().resolve()
    skill_dirs = discover_skill_dirs(src_path)
    if not skill_dirs:
        print(f"No SKILL.md found under {src_path}", file=sys.stderr)
        return 1

    imported = 0
    for sdir in skill_dirs:
        parsed = parse_skill_md(sdir / "SKILL.md")
        skill_slug = parsed["slug"]
        if args.category:
            target_cat = args.category
            reason = "cli-category"
        else:
            cls = classify_skill(parsed, config)
            target_cat = cls["category"]
            reason = cls["reason"]

        dst = SKILLS_DIR / target_cat / skill_slug
        existing = find_existing_skill_location(skill_slug)

        if args.dry_run:
            print(f"[DRY-RUN] {skill_slug} -> skills/{target_cat}/{skill_slug} ({reason})")
            imported += 1
            continue

        if existing and existing != dst:
            if args.overwrite:
                shutil.rmtree(existing)
            else:
                print(f"[SKIP] {skill_slug} already exists at {existing.relative_to(REPO_ROOT)} (use --overwrite)")
                continue

        copied = copy_skill_dir(sdir, dst, overwrite=args.overwrite)
        if not copied:
            print(f"[SKIP] {skill_slug} already exists at {dst.relative_to(REPO_ROOT)} (use --overwrite)")
            continue

        sources[skill_slug] = {
            "source_type": "local",
            "repo": args.source_label or "local-import",
            "url": "",
            "subpath": sdir.name,
            "commit": "",
            "imported_at": utc_now_iso(),
        }
        print(f"[OK] {skill_slug} -> skills/{target_cat}/{skill_slug} ({reason})")
        imported += 1

    if not args.dry_run:
        save_json(SOURCES_FILE, sources)
        rebuild_catalog_and_readme(config)
        print(f"\nDone! Imported {imported} local skill(s) and updated catalog.json + README.md.")

    return 0


def cmd_organize(args: argparse.Namespace) -> int:
    config = load_categories()
    ensure_category_dirs(config)
    sources = load_json(SOURCES_FILE, {})
    moved = 0

    # 1. Process inbox/
    if INBOX_DIR.exists():
        for sdir in discover_skill_dirs(INBOX_DIR):
            if sdir == INBOX_DIR:
                continue
            parsed = parse_skill_md(sdir / "SKILL.md")
            skill_slug = parsed["slug"]
            cls = classify_skill(parsed, config)
            target_cat = cls["category"]
            dst = SKILLS_DIR / target_cat / skill_slug

            if args.dry_run:
                print(f"[DRY-RUN INBOX] {sdir.relative_to(REPO_ROOT)} -> skills/{target_cat}/{skill_slug}")
                moved += 1
                continue

            existing = find_existing_skill_location(skill_slug)
            if existing and existing != dst:
                shutil.rmtree(existing)
            copy_skill_dir(sdir, dst, overwrite=True)
            shutil.rmtree(sdir)
            sources.setdefault(
                skill_slug,
                {
                    "source_type": "inbox",
                    "repo": "inbox",
                    "url": "",
                    "subpath": sdir.name,
                    "commit": "",
                    "imported_at": utc_now_iso(),
                },
            )
            print(f"[INBOX -> {target_cat}] {skill_slug}")
            moved += 1

    # 2. Optionally reclassify all existing skills in skills/
    if args.reclassify and SKILLS_DIR.exists():
        current_skills: list[tuple[str, Path]] = []
        for cat_dir in sorted(SKILLS_DIR.iterdir()):
            if not cat_dir.is_dir():
                continue
            for sdir in sorted(cat_dir.iterdir()):
                if sdir.is_dir() and (sdir / "SKILL.md").exists():
                    current_skills.append((cat_dir.name, sdir))

        for current_cat, sdir in current_skills:
            parsed = parse_skill_md(sdir / "SKILL.md")
            cls = classify_skill(parsed, config)
            new_cat = cls["category"]
            if new_cat != current_cat:
                dst = SKILLS_DIR / new_cat / sdir.name
                if args.dry_run:
                    print(f"[DRY-RUN MOVE] {sdir.name}: {current_cat} -> {new_cat}")
                    moved += 1
                    continue
                if dst.exists():
                    shutil.rmtree(dst)
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(sdir), str(dst))
                print(f"[MOVED] {sdir.name}: {current_cat} -> {new_cat}")
                moved += 1

    if not args.dry_run:
        save_json(SOURCES_FILE, sources)
        rebuild_catalog_and_readme(config)
        print(f"Organize complete ({moved} moved). Updated catalog.json and README.md.")
    return 0


def rebuild_catalog_and_readme(config: dict[str, Any]) -> dict[str, Any]:
    ensure_category_dirs(config)
    sources = load_json(SOURCES_FILE, {})
    categories = config.get("categories", [])
    cat_map = {c["slug"]: c for c in categories}

    skills_entries: list[dict[str, Any]] = []
    counts_by_cat: dict[str, int] = {c["slug"]: 0 for c in categories}

    for cat in categories:
        slug = cat["slug"]
        cat_dir = SKILLS_DIR / slug
        if not cat_dir.exists():
            continue
        for sdir in sorted(cat_dir.iterdir()):
            skill_md = sdir / "SKILL.md"
            if not sdir.is_dir() or not skill_md.exists():
                continue
            parsed = parse_skill_md(skill_md)
            cls = classify_skill(parsed, config)
            src_meta = sources.get(sdir.name) or sources.get(parsed["slug"]) or {}
            entry = {
                "name": parsed["name"],
                "slug": sdir.name,
                "category": slug,
                "category_name": cat["name"],
                "description": parsed["description"],
                "license": parsed["license"],
                "path": f"skills/{slug}/{sdir.name}",
                "skill_md": f"skills/{slug}/{sdir.name}/SKILL.md",
                "file_count": count_files(sdir),
                "matched_keywords": cls["matched_keywords"],
                "secondary_categories": cls["secondary_categories"],
                "classification_reason": cls["reason"],
                "source": src_meta,
            }
            skills_entries.append(entry)
            counts_by_cat[slug] = counts_by_cat.get(slug, 0) + 1

    catalog = {
        "generated_at": utc_now_iso(),
        "total_skills": len(skills_entries),
        "categories": [
            {
                "slug": c["slug"],
                "name": c["name"],
                "name_en": c.get("name_en", c["slug"]),
                "emoji": c.get("emoji", "📁"),
                "description": c.get("description", ""),
                "count": counts_by_cat.get(c["slug"], 0),
            }
            for c in categories
        ],
        "skills": skills_entries,
    }
    save_json(CATALOG_FILE, catalog)
    README_FILE.write_text(render_readme(catalog, cat_map), encoding="utf-8")
    return catalog


def _md_escape(text: str, max_len: int = 160) -> str:
    clean = re.sub(r"\s+", " ", text or "").strip()
    if len(clean) > max_len:
        clean = clean[: max_len - 1].rstrip() + "…"
    return clean.replace("|", "\\|")


def render_readme(catalog: dict[str, Any], cat_map: dict[str, Any]) -> str:
    total = catalog["total_skills"]
    active_cats = sum(1 for c in catalog["categories"] if c["count"] > 0)
    generated = catalog["generated_at"]

    lines: list[str] = [
        "# GitHub Skills Hub 技能下載與自動分類庫",
        "",
        "集中管理從 GitHub 下載的 Agent / Antigravity / Claude Code / Codex 技能（`SKILL.md`），並依據技能內容自動解析與歸類至對應領域資料夾。",
        "",
        f"> **目前收錄**：`{total}` 個技能 ｜ **已啟用分類**：`{active_cats}` / `{len(catalog['categories'])}` ｜ **最後更新**：`{generated}`",
        "",
        "## 目錄總覽",
        "",
        "| 分類 | 資料夾 | 技能數 | 說明 |",
        "| --- | --- | ---: | --- |",
    ]

    for c in catalog["categories"]:
        anchor = f"{c['slug']}"
        lines.append(
            f"| {c['emoji']} [{c['name']}](#{anchor}) | [`skills/{c['slug']}/`](skills/{c['slug']}/) | {c['count']} | {_md_escape(c['description'], 120)} |"
        )

    lines += ["", "## 分類技能清單", ""]

    skills_by_cat: dict[str, list[dict[str, Any]]] = {}
    for sk in catalog["skills"]:
        skills_by_cat.setdefault(sk["category"], []).append(sk)

    for c in catalog["categories"]:
        slug = c["slug"]
        items = skills_by_cat.get(slug, [])
        lines.append(f"<a id=\"{slug}\"></a>")
        lines.append(f"### {c['emoji']} {c['name']}（{c['name_en']}） — `{len(items)}`")
        lines.append("")
        if not items:
            lines.append("_尚無技能，下載相關 GitHub 技能後將自動歸類至此。_")
            lines.append("")
            continue

        lines.append("| 技能名稱 | 簡介 | 檔案數 | 關鍵詞 / 來源 |")
        lines.append("| --- | --- | ---: | --- |")
        for sk in items:
            src = sk.get("source") or {}
            if src.get("url"):
                src_str = f"[{src.get('repo', 'GitHub')}]({src['url']})"
            elif src.get("repo"):
                src_str = f"`{src['repo']}`"
            else:
                src_str = "-"
            kws = ", ".join(f"`{k}`" for k in sk.get("matched_keywords", [])[:4])
            meta_cell = f"{kws}<br>來源：{src_str}" if kws else f"來源：{src_str}"
            lines.append(
                f"| [**`{sk['name']}`**]({sk['skill_md']}) | {_md_escape(sk['description'], 150)} | {sk['file_count']} | {meta_cell} |"
            )
        lines.append("")

    lines += [
        "## 使用方式",
        "",
        "### 1. 從 GitHub 下載技能並自動分類（本機 CLI）",
        "",
        "支援整個 Repo、單一子資料夾或 `SKILL.md` 網址，會自動解析 `SKILL.md` 歸類並更新 `README.md` 與 `catalog.json`：",
        "",
        "```bash",
        "# 下載整個 GitHub 技能 Repo（會自動掃描裡面的所有 SKILL.md）",
        "python3 scripts/skill_manager.py download https://github.com/owner/repo",
        "",
        "# 只下載 Repo 中的特定技能資料夾",
        "python3 scripts/skill_manager.py download https://github.com/owner/repo/tree/main/skills/my-skill",
        "",
        "# 強制覆寫已存在的技能，或手動指定分類",
        "python3 scripts/skill_manager.py download owner/repo --overwrite",
        "python3 scripts/skill_manager.py download owner/repo --category ai-agents --overwrite",
        "```",
        "",
        "### 2. 直接在 GitHub 網頁版一鍵下載與自動分類（GitHub Actions）",
        "",
        "- **方式 A（手動貼網址）**：前往本 Repo 的 **Actions → Auto Categorize GitHub Skills → Run workflow**，貼上 GitHub 技能網址，即會自動下載、分類並 Commit 更新目錄。",
        "- **方式 B（拖曳上傳）**：將任何含 `SKILL.md` 的技能資料夾上傳到 `inbox/` 並推送到 `main`，GitHub Actions 會自動分類搬移到 `skills/<分類>/`。",
        "",
        "### 3. 匯入本機既有技能 / 重新分類 / 同步到 Antigravity",
        "",
        "```bash",
        "# 匯入本機資料夾內的技能",
        "python3 scripts/skill_manager.py import-local ~/.gemini/skills --overwrite",
        "",
        "# 整理 inbox/ 並更新目錄",
        "python3 scripts/skill_manager.py organize",
        "",
        "# 修改 categories.json 後，重新分類所有已收錄的技能",
        "python3 scripts/skill_manager.py organize --reclassify",
        "",
        "# 同步本庫技能到 Antigravity / Claude / Codex 本機技能目錄",
        "python3 scripts/skill_manager.py sync --target ~/.gemini/skills",
        "python3 scripts/skill_manager.py sync --category media-design --target ~/.gemini/skills",
        "```",
        "",
        "### 4. 自訂分類規則",
        "",
        "編輯 [`categories.json`](categories.json) 可隨時：",
        "- 新增或調整分類的 `keywords` 關鍵字清單",
        "- 在 `overrides` 欄位手動固定特定技能的分類（例如 `\"my-skill\": \"ai-agents\"`）",
        "- 修改後執行 `python3 scripts/skill_manager.py organize --reclassify`（或直接推送至 GitHub 由 Actions 自動執行）即可重新整理。",
        "",
    ]

    return "\n".join(lines)


def cmd_rebuild(_args: argparse.Namespace) -> int:
    config = load_categories()
    catalog = rebuild_catalog_and_readme(config)
    print(f"Rebuilt catalog.json and README.md ({catalog['total_skills']} skills).")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    config = load_categories()
    catalog = load_json(CATALOG_FILE, None) or rebuild_catalog_and_readme(config)
    skills = catalog.get("skills", [])
    if args.category:
        skills = [s for s in skills if s["category"] == args.category]

    if args.json:
        print(json.dumps(skills, ensure_ascii=False, indent=2))
        return 0

    if not skills:
        print("No skills found.")
        return 0

    for s in skills:
        print(f"[{s['category']}] {s['name']} ({s['file_count']} files) - {_md_escape(s['description'], 80)}")
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    config = load_categories()
    catalog = load_json(CATALOG_FILE, None) or rebuild_catalog_and_readme(config)
    target_dir = Path(args.target).expanduser().resolve()
    target_dir.mkdir(parents=True, exist_ok=True)

    skills = catalog.get("skills", [])
    if args.category:
        skills = [s for s in skills if s["category"] == args.category]
    if args.skill:
        skills = [s for s in skills if s["name"] == args.skill or s["slug"] == args.skill]

    synced = 0
    for sk in skills:
        src = REPO_ROOT / sk["path"]
        dst = target_dir / sk["slug"]
        if args.dry_run:
            print(f"[DRY-RUN SYNC] {src.relative_to(REPO_ROOT)} -> {dst}")
            synced += 1
            continue
        if copy_skill_dir(src, dst, overwrite=args.overwrite):
            print(f"[SYNCED] {sk['slug']} -> {dst}")
            synced += 1
        else:
            print(f"[SKIP] {dst} already exists (use --overwrite)")

    print(f"Synced {synced} skill(s) to {target_dir}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="skill_manager.py",
        description="Download Agent/Antigravity skills from GitHub and automatically categorize them.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_dl = sub.add_parser("download", help="Download skill(s) from a GitHub repo or folder URL and auto-categorize.")
    p_dl.add_argument("target", help="GitHub URL (repo/tree/blob) or 'owner/repo[/subpath]'")
    p_dl.add_argument("--category", help="Override auto-classification with a specific category slug")
    p_dl.add_argument("--overwrite", action="store_true", help="Overwrite if the skill already exists")
    p_dl.add_argument("--dry-run", action="store_true", help="Preview classification without modifying files")
    p_dl.set_defaults(func=cmd_download)

    p_imp = sub.add_parser("import-local", help="Import skill(s) from a local directory and auto-categorize.")
    p_imp.add_argument("path", help="Path to a skill folder or parent folder containing skills")
    p_imp.add_argument("--source-label", default="", help="Optional source label recorded in sources.json")
    p_imp.add_argument("--category", help="Override auto-classification with a specific category slug")
    p_imp.add_argument("--overwrite", action="store_true", help="Overwrite if the skill already exists")
    p_imp.add_argument("--dry-run", action="store_true", help="Preview classification without modifying files")
    p_imp.set_defaults(func=cmd_import_local)

    p_org = sub.add_parser("organize", help="Classify skills in inbox/ and optionally reclassify all existing skills.")
    p_org.add_argument("--reclassify", action="store_true", help="Re-evaluate and move existing skills based on categories.json")
    p_org.add_argument("--dry-run", action="store_true", help="Preview moves without modifying files")
    p_org.set_defaults(func=cmd_organize)

    p_reb = sub.add_parser("rebuild", help="Rebuild catalog.json and README.md from current skills/ folders.")
    p_reb.set_defaults(func=cmd_rebuild)

    p_ls = sub.add_parser("list", help="List categorized skills.")
    p_ls.add_argument("--category", help="Filter by category slug")
    p_ls.add_argument("--json", action="store_true", help="Output JSON")
    p_ls.set_defaults(func=cmd_list)

    p_sync = sub.add_parser("sync", help="Copy categorized skills into a flat local skills directory (e.g. ~/.gemini/skills).")
    p_sync.add_argument("--target", default="~/.gemini/skills", help="Destination directory (default: ~/.gemini/skills)")
    p_sync.add_argument("--category", help="Only sync skills from this category")
    p_sync.add_argument("--skill", help="Only sync a single skill by name/slug")
    p_sync.add_argument("--overwrite", action="store_true", help="Overwrite existing skills at target")
    p_sync.add_argument("--dry-run", action="store_true", help="Preview sync without copying files")
    p_sync.set_defaults(func=cmd_sync)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
