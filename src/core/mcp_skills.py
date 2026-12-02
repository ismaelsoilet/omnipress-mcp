"""Native MCP Skills (`io.modelcontextprotocol/skills`) with SHA-256 verification.

Scans `.agents/skills/*/SKILL.md` and exposes:
- `skills/list`: compact index using 2-tier progressive disclosure (`listed` flag)
- `skills/get`: full `SKILL.md` + file manifest with SHA-256 digests
- `skill://omnipress/<name>` resource fallback for `resources/read`
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from pydantic import ConfigDict
from mcp.types import RequestParams, Result


class _DictResult(Result):
    model_config = ConfigDict(extra="allow")

CORE_LISTED_SKILLS = {
    "omnipress",
    "omnipress-darkchannel",
    "omnipress-govtech",
    "omnipress-tax-legal",
    "omnipress-tech",
    "omnipress-youtube-documentary",
    "content-factory",
    "remotion-render",
    "reel-export",
    "youtube-thumbnail-design",
}


class SkillsListParams(RequestParams):
    model_config = ConfigDict(extra="allow")


class SkillsGetParams(RequestParams):
    model_config = ConfigDict(extra="allow")
    name: Optional[str] = None
    uri: Optional[str] = None


class DirectoryReadParams(RequestParams):
    model_config = ConfigDict(extra="allow")
    uri: str


def compute_sha256(content: str | bytes) -> str:
    data = content.encode("utf-8") if isinstance(content, str) else content
    return hashlib.sha256(data).hexdigest()


def parse_yaml_frontmatter(markdown_text: str) -> Tuple[Dict[str, Any], str]:
    match = re.match(r"^\s*---\s*\n(.*?)\n---\s*\n?(.*)$", markdown_text, re.DOTALL)
    if not match:
        return {}, markdown_text

    raw_yaml, body = match.group(1), match.group(2)
    meta: Dict[str, Any] = {}
    for line in raw_yaml.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        key, val = stripped.split(":", 1)
        key = key.strip()
        val = val.strip()
        if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
            val = val[1:-1]
        elif val.lower() in ("true", "false"):
            meta[key] = val.lower() == "true"
            continue
        meta[key] = val
    return meta, body


@dataclass
class SkillEntry:
    name: str
    description: str
    uri: str
    sha256: str
    version: str
    listed: bool
    content: str
    metadata: Dict[str, Any] = field(default_factory=dict)
    raw_frontmatter: Dict[str, Any] = field(default_factory=dict)
    manifest: List[Dict[str, Any]] = field(default_factory=list)


def scan_skills_directory(
    skills_dir: Path,
    server_name: str = "omnipress",
    core_listed: Optional[set[str]] = None,
) -> List[SkillEntry]:
    if not skills_dir.exists():
        return []

    listed_allowlist = core_listed if core_listed is not None else CORE_LISTED_SKILLS
    entries: List[SkillEntry] = []

    for subdir in sorted(skills_dir.iterdir()):
        if not subdir.is_dir():
            continue
        skill_md = subdir / "SKILL.md"
        if not skill_md.exists():
            continue

        content = skill_md.read_text(encoding="utf-8")
        fm, _ = parse_yaml_frontmatter(content)
        name = str(fm.get("name") or subdir.name)
        description = str(fm.get("description") or "")
        version = str(fm.get("version") or "1.0.0")
        if "listed" in fm and isinstance(fm["listed"], bool):
            listed = fm["listed"]
        else:
            listed = name in listed_allowlist

        manifest: List[Dict[str, Any]] = []
        for file_path in sorted(subdir.rglob("*")):
            if not file_path.is_file() or file_path == skill_md:
                continue
            rel = str(file_path.relative_to(subdir))
            try:
                file_text = file_path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                raw_bytes = file_path.read_bytes()
                manifest.append(
                    {
                        "path": rel,
                        "sha256": compute_sha256(raw_bytes),
                        "size_bytes": len(raw_bytes),
                    }
                )
                continue
            manifest.append(
                {
                    "path": rel,
                    "sha256": compute_sha256(file_text),
                    "size_bytes": len(file_text.encode("utf-8")),
                    "content": file_text,
                }
            )

        entries.append(
            SkillEntry(
                name=name,
                description=description,
                uri=f"skill://{server_name}/{name}",
                sha256=compute_sha256(content),
                version=version,
                listed=listed,
                content=content,
                metadata={"directory": subdir.name},
                raw_frontmatter=fm,
                manifest=manifest,
            )
        )

    return entries


def register_mcp_skills(mcp: Any, skills_dir: Path) -> List[SkillEntry]:
    """Register `skills/list`, `skills/get`, and `skill://omnipress/{name}` resource."""
    skills = scan_skills_directory(skills_dir)
    by_name = {s.name: s for s in skills}
    by_uri = {s.uri: s for s in skills}

    if hasattr(mcp, "resource"):
        @mcp.resource("skill://omnipress/{name}")
        def read_skill_resource(name: str) -> str:
            skill = by_name.get(name)
            if not skill:
                raise ValueError(f"Skill '{name}' not found")
            return skill.content

    lowlevel = getattr(mcp, "_lowlevel_server", None)
    if lowlevel is None:
        return skills

    def _to_sep2640_skill(s: SkillEntry) -> Dict[str, Any]:
        resources = [
            {
                "uri": f"{s.uri}/SKILL.md",
                "digest": f"sha256:{s.sha256}",
                "size": len(s.content.encode("utf-8")),
            },
            *[
                {
                    "uri": f"{s.uri}/{item['path']}",
                    "digest": f"sha256:{item['sha256']}",
                    "size": item["size_bytes"],
                }
                for item in s.manifest
            ],
        ]
        return {
            "name": s.name,
            "description": s.description,
            "uri": s.uri,
            "sha256": s.sha256,
            "version": s.version,
            "listed": s.listed,
            "metadata": s.metadata,
            "frontmatter": s.raw_frontmatter or {
                "name": s.name,
                "description": s.description,
            },
            "resources": resources,
        }

    async def handle_skills_list(_req: SkillsListParams) -> _DictResult:
        return _DictResult.model_validate(
            {
                "ttlMs": 300000,
                "cacheScope": "public",
                "skills": [_to_sep2640_skill(s) for s in skills],
            }
        )

    async def handle_skills_get(req: SkillsGetParams) -> _DictResult:
        found = None
        if req.uri and (req.uri in by_uri or req.uri.removesuffix("/SKILL.md") in by_uri):
            found = by_uri.get(req.uri) or by_uri.get(req.uri.removesuffix("/SKILL.md"))
        elif req.name and req.name in by_name:
            found = by_name[req.name]
        if not found:
            raise ValueError(f"Skill '{req.name or req.uri or ''}' not found")

        payload = _to_sep2640_skill(found)
        payload["content"] = found.content
        payload["manifest"] = found.manifest
        return _DictResult.model_validate(payload)

    async def handle_directory_read(req: DirectoryReadParams) -> _DictResult:
        normalized = (req.uri or "").rstrip("/")
        found = by_uri.get(normalized)
        if not found:
            raise ValueError(f"Skill directory '{req.uri}' not found")
        return _DictResult.model_validate(
            {
                "resources": [
                    {
                        "uri": f"{found.uri}/SKILL.md",
                        "name": "SKILL.md",
                        "mimeType": "text/markdown",
                        "size": len(found.content.encode("utf-8")),
                    },
                    *[
                        {
                            "uri": f"{found.uri}/{item['path']}",
                            "name": item["path"],
                            "mimeType": "text/plain",
                            "size": item["size_bytes"],
                        }
                        for item in found.manifest
                    ],
                ]
            }
        )

    lowlevel.add_request_handler("skills/list", SkillsListParams, handle_skills_list)
    lowlevel.add_request_handler("skills/get", SkillsGetParams, handle_skills_get)
    lowlevel.add_request_handler("resources/directory/read", DirectoryReadParams, handle_directory_read)
    return skills
