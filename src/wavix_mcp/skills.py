import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

import httpx
import yaml
from fastmcp.exceptions import ResourceError
from fastmcp.resources import Resource
from fastmcp.server.providers.base import Provider
from fastmcp.utilities.components import FastMCPComponent
from fastmcp.utilities.versions import VersionSpec

logger = logging.getLogger(__name__)

SKILLS_BASE = "https://raw.githubusercontent.com/Wavix/ai/main/skills"
TTL = 86400
RETRY_AFTER = 300
FETCH_TIMEOUT = 10
NAME_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
REFERENCE_RE = re.compile(r"\[((?:\\.|[^\]\\])+)\]\(references/([a-z0-9]+(?:-[a-z0-9]+)*\.md)\)")
FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)
SCHEME = "skill://"
MIME = "text/markdown"


@dataclass
class _Entry:
    text: str | None
    etag: str | None
    expires: float


class WavixSkillsProvider(Provider):
    def __init__(
        self, client: httpx.AsyncClient, clock: Callable[[], float] = time.monotonic
    ) -> None:
        super().__init__()
        self._client = client
        self._clock = clock
        self._cache: dict[str, _Entry] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def _fetch(self, url: str) -> str | None:
        entry = self._cache.get(url)
        if entry and self._clock() < entry.expires:
            return entry.text
        lock = self._locks.setdefault(url, asyncio.Lock())
        async with lock:
            entry = self._cache.get(url)
            if entry and self._clock() < entry.expires:
                return entry.text
            headers = {"If-None-Match": entry.etag} if entry and entry.etag else None
            try:
                response = await asyncio.wait_for(
                    self._client.get(url, headers=headers), timeout=FETCH_TIMEOUT
                )
            except (httpx.HTTPError, asyncio.TimeoutError) as exc:
                return self._keep(url, entry, f"{type(exc).__name__}: {exc}")
            now = self._clock()
            if response.status_code == 304 and entry is not None:
                self._cache[url] = _Entry(entry.text, entry.etag, now + TTL)
                return entry.text
            if response.status_code == 200:
                self._cache[url] = _Entry(response.text, response.headers.get("etag"), now + TTL)
                return response.text
            return self._keep(url, entry, f"status {response.status_code}")

    def _keep(self, url: str, entry: _Entry | None, reason: str) -> str | None:
        logger.warning("Skill fetch failed for %s (%s)", url, reason)
        text = entry.text if entry else None
        etag = entry.etag if entry else None
        self._cache[url] = _Entry(text, etag, self._clock() + RETRY_AFTER)
        return text

    async def _manifest(self) -> list[str]:
        text = await self._fetch(f"{SKILLS_BASE}/.sync-manifest")
        if text is None:
            return []
        names: list[str] = []
        for line in text.splitlines():
            name = line.strip()
            if not name:
                continue
            if NAME_RE.match(name):
                names.append(name)
            else:
                logger.warning("Skipping skill with invalid name %r", name)
        return names

    def _reader(self, url: str) -> Callable[[], Awaitable[str]]:
        async def read() -> str:
            text = await self._fetch(url)
            if text is None:
                raise ResourceError(f"Skill file not available: {url}")
            return text

        return read

    async def _skill_resources(self, name: str) -> list[Resource]:
        base = f"{SKILLS_BASE}/{name}"
        text = await self._fetch(f"{base}/SKILL.md")
        if text is None:
            logger.warning("Skipping skill %s: SKILL.md not available", name)
            return []
        description = self._description(name, text)
        if description is None:
            return []
        resources: list[Resource] = [
            Resource.from_function(
                self._reader(f"{base}/SKILL.md"),
                f"{SCHEME}{name}/SKILL.md",
                name=name,
                description=description,
                mime_type=MIME,
            )
        ]
        seen: set[str] = set()
        for match in REFERENCE_RE.finditer(text):
            file = match.group(2)
            if file in seen:
                continue
            seen.add(file)
            resources.append(
                Resource.from_function(
                    self._reader(f"{base}/references/{file}"),
                    f"{SCHEME}{name}/references/{file}",
                    name=re.sub(r"\\(.)", r"\1", match.group(1)),
                    description=f"Reference file of the {name} skill",
                    mime_type=MIME,
                )
            )
        return resources

    @staticmethod
    def _description(name: str, text: str) -> str | None:
        match = FRONTMATTER_RE.match(text)
        if not match:
            logger.warning("Skipping skill %s: no frontmatter", name)
            return None
        try:
            data = yaml.safe_load(match.group(1))
        except yaml.YAMLError as exc:
            logger.warning("Skipping skill %s: frontmatter is not YAML (%s)", name, exc)
            return None
        if not isinstance(data, dict):
            logger.warning("Skipping skill %s: frontmatter is not a mapping", name)
            return None
        if data.get("name") != name:
            logger.warning("Skipping skill %s: frontmatter name %r differs", name, data.get("name"))
            return None
        description = data.get("description")
        if not isinstance(description, str) or not description.strip():
            logger.warning("Skipping skill %s: description is not a non-empty string", name)
            return None
        return description

    async def _list_resources(self) -> Sequence[Resource]:
        names = await self._manifest()
        groups = await asyncio.gather(*(self._skill_resources(n) for n in names))
        return [resource for group in groups for resource in group]

    async def get_tasks(self) -> Sequence[FastMCPComponent]:
        return []

    async def _get_resource(self, uri: str, version: VersionSpec | None = None) -> Resource | None:
        if version is not None or not uri.startswith(SCHEME):
            return None
        name = uri[len(SCHEME) :].split("/", 1)[0]
        if name not in await self._manifest():
            return None
        for resource in await self._skill_resources(name):
            if str(resource.uri) == uri:
                return resource
        return None
