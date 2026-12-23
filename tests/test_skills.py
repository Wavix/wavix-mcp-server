import asyncio
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import httpx
import pytest
from fastmcp import Client, FastMCP
from mcp.shared.exceptions import McpError

from wavix_mcp import skills
from wavix_mcp.skills import WavixSkillsProvider

pytestmark = pytest.mark.anyio

REAL_SKILL = Path(__file__).parent / "fixtures" / "wavix-api-integration" / "SKILL.md"
B = "https://raw.githubusercontent.com/Wavix/ai/main/skills"
MANIFEST = "wavix-alpha\nwavix-beta\n"
ALPHA = (
    "---\nname: wavix-alpha\ndescription: Alpha skill.\n---\n\n# Alpha\n\n"
    "See [Send a \\[first\\] request](references/first-request.md).\n\n"
    "## References\n\n- [Send a \\[first\\] request](references/first-request.md)\n"
)
BETA = "---\nname: wavix-beta\ndescription: Beta skill.\n---\n\n# Beta\n"
REF = "# First request\n"

Files = dict[str, tuple[int, str, str | None] | Exception]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class Github:
    def __init__(self, files: Files) -> None:
        self.files = files
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        entry = self.files.get(str(request.url))
        if entry is None:
            return httpx.Response(404)
        if isinstance(entry, Exception):
            raise entry
        status, text, etag = entry
        if etag is not None and request.headers.get("If-None-Match") == etag:
            return httpx.Response(304)
        return httpx.Response(status, text=text, headers={"ETag": etag} if etag else None)


@pytest.fixture
def github() -> Github:
    return Github(
        {
            f"{B}/.sync-manifest": (200, MANIFEST, '"m1"'),
            f"{B}/wavix-alpha/SKILL.md": (200, ALPHA, '"a1"'),
            f"{B}/wavix-beta/SKILL.md": (200, BETA, '"b1"'),
            f"{B}/wavix-alpha/references/first-request.md": (200, REF, '"r1"'),
        }
    )


@pytest.fixture
def clock() -> list[float]:
    return [0.0]


Build = Callable[[Github, list[float]], FastMCP]


@pytest.fixture
async def build() -> AsyncIterator[Build]:
    clients: list[httpx.AsyncClient] = []

    def make(github: Github, clock: list[float]) -> FastMCP:
        mcp = FastMCP("t")
        client = httpx.AsyncClient(transport=httpx.MockTransport(github))
        clients.append(client)
        mcp.add_provider(WavixSkillsProvider(client, clock=lambda: clock[0]))
        return mcp

    yield make
    for client in clients:
        await client.aclose()


async def test_lists_one_resource_per_manifest_skill(
    github: Github, clock: list[float], build: Build
) -> None:
    async with Client(build(github, clock)) as client:
        resources = {str(r.uri): r for r in await client.list_resources()}
        alpha = resources["skill://wavix-alpha/SKILL.md"]
        assert (alpha.name, alpha.description, alpha.mimeType) == (
            "wavix-alpha",
            "Alpha skill.",
            "text/markdown",
        )
        assert "skill://wavix-beta/SKILL.md" in resources
        contents = await client.read_resource("skill://wavix-alpha/SKILL.md")
        assert contents[0].text == ALPHA  # type: ignore[union-attr]


async def test_lists_linked_reference_files_once(
    github: Github, clock: list[float], build: Build
) -> None:
    uris = [str(r.uri) for r in await build(github, clock).list_resources()]
    assert uris.count("skill://wavix-alpha/references/first-request.md") == 1
    async with Client(build(github, clock)) as client:
        uri = "skill://wavix-alpha/references/first-request.md"
        matching = [r for r in await client.list_resources() if str(r.uri) == uri]
        assert len(matching) == 1
        assert matching[0].name == "Send a [first] request"
        contents = await client.read_resource(uri)
        assert contents[0].text == REF  # type: ignore[union-attr]


async def test_adding_the_provider_fetches_nothing(
    github: Github, clock: list[float], build: Build
) -> None:
    build(github, clock)
    assert github.requests == []


async def test_revalidates_after_a_day_with_the_etag(
    github: Github, clock: list[float], build: Build
) -> None:
    async with Client(build(github, clock)) as client:
        first = {str(r.uri) for r in await client.list_resources()}
        count = len(github.requests)
        await client.list_resources()
        assert len(github.requests) == count
        clock[0] = 86401
        third = {str(r.uri) for r in await client.list_resources()}
        manifest = [r for r in github.requests[count:] if str(r.url) == f"{B}/.sync-manifest"]
        assert [r.headers.get("If-None-Match") for r in manifest] == ['"m1"']
        assert third == first
        assert {"skill://wavix-alpha/SKILL.md", "skill://wavix-beta/SKILL.md"} <= third
        count = len(github.requests)
        clock[0] = 86401 + 301
        assert {str(r.uri) for r in await client.list_resources()} == first
        assert len(github.requests) == count


async def test_serves_the_last_good_copy_when_github_fails(
    github: Github, clock: list[float], build: Build
) -> None:
    async with Client(build(github, clock)) as client:
        first = {str(r.uri) for r in await client.list_resources()}
        await client.read_resource("skill://wavix-alpha/SKILL.md")
        clock[0] = 86401
        for url in list(github.files):
            github.files[url] = httpx.ConnectError("down")
        assert {str(r.uri) for r in await client.list_resources()} == first
        contents = await client.read_resource("skill://wavix-alpha/SKILL.md")
        assert contents[0].text == ALPHA  # type: ignore[union-attr]


@pytest.mark.parametrize("status", [404, 500])
async def test_serves_the_last_good_copy_on_an_error_status(
    github: Github, clock: list[float], build: Build, status: int
) -> None:
    async with Client(build(github, clock)) as client:
        first = {str(r.uri) for r in await client.list_resources()}
        clock[0] = 86401
        for url in list(github.files):
            github.files[url] = (status, "", None)
        assert {str(r.uri) for r in await client.list_resources()} == first
        contents = await client.read_resource("skill://wavix-alpha/SKILL.md")
        assert contents[0].text == ALPHA  # type: ignore[union-attr]


async def test_a_cold_failure_backs_off_for_five_minutes(clock: list[float], build: Build) -> None:
    cold = Github({f"{B}/.sync-manifest": httpx.ConnectError("down")})
    async with Client(build(cold, clock)) as client:
        assert await client.list_resources() == []
        count = len(cold.requests)
        clock[0] = 60
        assert await client.list_resources() == []
        assert len(cold.requests) == count
        clock[0] = 300
        assert await client.list_resources() == []
        assert len(cold.requests) == count + 1


async def test_skips_invalid_skills(clock: list[float], build: Build) -> None:
    manifest = (
        "../etc\nwavix-gone\nwavix-list\nwavix-other\nwavix-num\nwavix-bare\n"
        "wavix-yaml\nwavix-blank\nwavix-beta\n"
    )
    files: Files = {
        f"{B}/.sync-manifest": (200, manifest, None),
        f"{B}/wavix-list/SKILL.md": (200, "---\n- a\n- b\n---\n", None),
        f"{B}/wavix-other/SKILL.md": (200, "---\nname: wavix-else\ndescription: x\n---\n", None),
        f"{B}/wavix-num/SKILL.md": (200, "---\nname: wavix-num\ndescription: 42\n---\n", None),
        f"{B}/wavix-bare/SKILL.md": (200, "# No frontmatter\n", None),
        f"{B}/wavix-yaml/SKILL.md": (200, "---\nname: [unclosed\n---\n", None),
        f"{B}/wavix-blank/SKILL.md": (
            200,
            '---\nname: wavix-blank\ndescription: "  "\n---\n',
            None,
        ),
        f"{B}/wavix-beta/SKILL.md": (200, BETA, None),
    }
    async with Client(build(Github(files), clock)) as client:
        assert [str(r.uri) for r in await client.list_resources()] == [
            "skill://wavix-beta/SKILL.md"
        ]
        for uri in ("skill://wavix-gone/SKILL.md", "skill://wavix-missing/SKILL.md"):
            with pytest.raises(McpError, match="Unknown resource"):
                await client.read_resource(uri)


async def test_reading_an_unlinked_reference_is_unknown(
    github: Github, clock: list[float], build: Build
) -> None:
    github.files[f"{B}/wavix-alpha/references/other.md"] = (200, "# Other\n", None)
    async with Client(build(github, clock)) as client:
        with pytest.raises(McpError, match="Unknown resource"):
            await client.read_resource("skill://wavix-alpha/references/other.md")


async def test_a_listed_reference_that_cannot_be_fetched_fails_the_read(
    github: Github, clock: list[float], build: Build
) -> None:
    github.files[f"{B}/wavix-alpha/references/first-request.md"] = httpx.ConnectError("down")
    async with Client(build(github, clock)) as client:
        uris = {str(r.uri) for r in await client.list_resources()}
        assert "skill://wavix-alpha/references/first-request.md" in uris
        with pytest.raises(McpError, match="Skill file not available"):
            await client.read_resource("skill://wavix-alpha/references/first-request.md")


REAL_DESCRIPTION = (
    "Set up code that calls the Wavix API, from creating and restricting an API key "
    "and authenticating with a Bearer token to installing the official Wavix SDK for "
    "Node.js, Python, Ruby, or Go, handling errors, retries, rate limits, and "
    "pagination, and testing in the sandbox. Use when the user wants to call Wavix "
    "from their own application or script, add a Wavix SDK to a project, choose "
    "between an SDK and plain HTTP, fix authentication, error, or retry handling in a"
    " Wavix integration, or move an integration from the sandbox to production. For "
    "the requests Wavix sends to the application, use wavix-webhooks; for the calls "
    "one task needs, use that task's skill, such as wavix-sms-mms."
)


async def test_lists_a_real_generated_skill(clock: list[float], build: Build) -> None:
    text = REAL_SKILL.read_text()
    files: Files = {
        f"{B}/.sync-manifest": (200, "wavix-api-integration\n", None),
        f"{B}/wavix-api-integration/SKILL.md": (200, text, None),
    }
    async with Client(build(Github(files), clock)) as client:
        resources = {str(r.uri): r for r in await client.list_resources()}
        assert set(resources) == {
            "skill://wavix-api-integration/SKILL.md",
            "skill://wavix-api-integration/references/first-request.md",
        }
        assert resources["skill://wavix-api-integration/SKILL.md"].description == REAL_DESCRIPTION


async def test_reads_fetch_only_what_they_need(
    github: Github, clock: list[float], build: Build
) -> None:
    mcp = build(github, clock)

    @mcp.resource("wavix://docs/x")
    def doc() -> str:
        return "doc"

    async with Client(mcp) as client:
        contents = await client.read_resource("wavix://docs/x")
        assert contents[0].text == "doc"  # type: ignore[union-attr]
        assert github.requests == []
        contents = await client.read_resource("skill://wavix-beta/SKILL.md")
        assert contents[0].text == BETA  # type: ignore[union-attr]
        assert [str(r.url) for r in github.requests] == [
            f"{B}/.sync-manifest",
            f"{B}/wavix-beta/SKILL.md",
        ]


async def test_start_up_task_registration_fetches_nothing(github: Github) -> None:
    async with httpx.AsyncClient(transport=httpx.MockTransport(github)) as http:
        provider = WavixSkillsProvider(http)
        assert await provider.get_tasks() == []
        assert github.requests == []


async def test_a_fetch_past_the_deadline_counts_as_a_failure(
    monkeypatch: pytest.MonkeyPatch, clock: list[float]
) -> None:
    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.Event().wait()
        return httpx.Response(200, text=MANIFEST)

    monkeypatch.setattr(skills, "FETCH_TIMEOUT", 0.05)
    async with httpx.AsyncClient(transport=httpx.MockTransport(slow)) as http:
        provider = WavixSkillsProvider(http, clock=lambda: clock[0])
        assert await asyncio.wait_for(provider.list_resources(), 1) == []
