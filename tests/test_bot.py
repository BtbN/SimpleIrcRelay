import asyncio
import hashlib
import hmac
import json
import os
from types import SimpleNamespace

import pytest
from aiohttp import web

from simpleircrelay.bot import AioSimpleIRCClient
from simpleircrelay.shortlinks import ShortLinks


class FakeConnection:
    def __init__(self):
        self.lines = []

    def privmsg(self, channel, text):
        self.lines.append((channel, text))

    def disconnect(self, *args):
        pass


def comment(number, body, title="avcodec/foo: fix bar", private=False):
    return {
        "action": "created",
        "is_pull": True,
        "repository": {"full_name": "FFmpeg/FFmpeg", "private": private},
        "sender": {"username": "alice"},
        "issue": {"number": number, "title": title, "body": "description", "state": "open",
                  "user": {"username": "bob"}, "labels": [{"name": "avcodec"}]},
        "comment": {"body": body, "html_url": f"https://forge.example/FFmpeg/FFmpeg/pulls/{number}#issuecomment-1"},
    }


async def run_bot(monkeypatch, tmp_path, answers, scenario):
    """Runs scenario(client) against an OpenAI stand-in that replies with answers in turn.

    Returns the posted (channel, text) lines and the requests the stand-in received.
    """
    requests = []

    async def responses(req):
        requests.append(await req.json())
        answer = answers.pop(0)
        if answer is None:
            raise web.HTTPInternalServerError()
        await asyncio.sleep(answer.pop("delay", 0))
        return web.json_response({"output": [
            {"type": "reasoning", "summary": []},
            {"type": "message", "phase": "commentary", "content": [{"type": "output_text", "text": "commentary"}]},
            {"type": "message", "content": [{"type": "output_text", "text": json.dumps(answer)}]},
        ]})

    app = web.Application()
    app.router.add_post("/v1/responses", responses)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    monkeypatch.setenv("OPENAI_API_KEY", "0000")
    monkeypatch.setenv("OPENAI_BASE_URL", f"http://127.0.0.1:{port}/v1")
    monkeypatch.setenv("IRC_HIDE_REPO", "FFmpeg/FFmpeg")
    monkeypatch.setenv("IRC_COMMENT_MAX_LENGTH", "160")
    monkeypatch.setenv("IRC_SHORTLINK_URL", "https://s.example/")
    monkeypatch.setenv("IRC_SHORTLINK_DB", str(tmp_path / "links.sqlite"))
    client = AioSimpleIRCClient("#all", "#major", "localhost", 0)
    client.connection = FakeConnection()
    try:
        await scenario(client)
    finally:
        await runner.cleanup()
    return client.connection.lines, requests


async def summaries_done(client):
    while client.unsummarized_comments:
        await asyncio.sleep(0.01)


def test_comments_are_summarized_in_order(monkeypatch, tmp_path):
    async def scenario(client):
        client.post("earlier line", "message")
        client.handle_issue_comment(comment(1, "I do not like this\nat all"))
        client.handle_issue_comment(comment(2, "typo in line 3"))
        await summaries_done(client)

    answers = [{"summary": "rejects the patch", "major": True, "delay": 0.2},
               {"summary": "points out\na typo\x03 " + "x" * 300, "major": False},
               {"summary": "points out a typo", "major": False}]
    lines, requests = asyncio.run(run_bot(monkeypatch, tmp_path, answers, scenario))

    rejected = "PR #1 avcodec/foo: fix bar | a⁠lice: rejects the patch https://s.example/1"
    assert lines[2:4] == [("#all", rejected), ("#major", rejected)]
    assert lines[4:] == [("#all", "PR #2 avcodec/foo: fix bar | a⁠lice: points out a typo https://s.example/2")]

    context = json.loads(requests[1]["input"])
    assert context["title"] == "avcodec/foo: fix bar"
    assert context["comment"] == "typo in line 3"
    assert context["recent_irc_lines"] == ["earlier line", rejected]
    assert requests[1]["model"] == "gpt-6-luna"

    again, too_long, shorten = requests[2]["input"]
    assert again == {"role": "user", "content": requests[1]["input"]}
    assert too_long["role"] == "assistant" and json.loads(too_long["content"])["summary"].endswith("xxx")
    assert shorten == {"role": "user", "content": "Your summary has 318 characters. Shorten it to at most 103."}


@pytest.mark.parametrize("second_answer", [{"summary": "still much " + "too long " * 20, "major": True}, None])
def test_summaries_the_model_does_not_shorten_are_cut_between_words(monkeypatch, tmp_path, second_answer):
    async def scenario(client):
        client.handle_issue_comment(comment(1, "text"))
        await summaries_done(client)

    answers = [{"summary": "much " + "too long " * 20, "major": False}, second_answer]
    lines, _ = asyncio.run(run_bot(monkeypatch, tmp_path, answers, scenario))
    assert [channel for channel, _ in lines] == (["#all", "#major"] if second_answer else ["#all"])
    text = lines[0][1]
    assert text.endswith((" too… https://s.example/1", " long… https://s.example/1"))
    assert 150 < len(text) <= 160


def test_comments_are_throttled_when_the_model_fails(monkeypatch, tmp_path, capsys):
    async def scenario(client):
        client.handle_issue_comment(comment(1, "text"))
        client.handle_issue_comment(comment(1, "text"))
        client.handle_issue_comment(comment(1, "text"))
        await summaries_done(client)
        client.flush_comment_buckets()

    lines, _ = asyncio.run(run_bot(monkeypatch, tmp_path, [None, None, None], scenario))
    assert lines == [("#all", "Comment on PR #1 avcodec/foo: fix bar by a⁠lice https://s.example/1"),
                     ("#all", "2 new comments on PR #1 avcodec/foo: fix bar https://s.example/1")]
    assert "0000" not in capsys.readouterr().out


def test_comments_of_private_repositories_are_not_sent_to_the_model(monkeypatch, tmp_path):
    async def scenario(client):
        client.handle_issue_comment(comment(1, "text", private=True))

    lines, requests = asyncio.run(run_bot(monkeypatch, tmp_path, [], scenario))
    assert len(lines) == 1 and not requests


def test_lines_of_private_repositories_are_not_sent_to_the_model(monkeypatch, tmp_path):
    async def scenario(client):
        await forgejo_request(client, "issue_comment", comment(1, "text", private=True))
        await forgejo_request(client, "issue_comment", comment(2, "text"))
        await summaries_done(client)

    answers = [{"summary": "summary", "major": False}]
    lines, (request,) = asyncio.run(run_bot(monkeypatch, tmp_path, answers, scenario))
    assert len(lines) == 2
    assert '"recent_irc_lines":[]' in json.dumps(request["input"]).replace("\\", "")


def test_long_lines_keep_their_link(monkeypatch, tmp_path):
    async def scenario(client):
        client.use_color = True
        client.openai_api_key = None
        client.handle_issue_comment(comment(1, "text", title="é" * 255))

    (_, text), = asyncio.run(run_bot(monkeypatch, tmp_path, [], scenario))[0]
    assert text.endswith("é https://s.example/1")
    assert len(text.encode()) <= 400


def test_shutdown_posts_comments_still_being_summarized(monkeypatch, tmp_path):
    async def scenario(client):
        client.handle_issue_comment(comment(1, "text"))
        client.handle_issue_comment(comment(2, "text"))
        await asyncio.sleep(0.1)
        await client.shutdown()
        await asyncio.sleep(0.1)

    answers = [{"summary": "slow", "major": False, "delay": 1}]
    lines, _ = asyncio.run(run_bot(monkeypatch, tmp_path, answers, scenario))
    assert [text.split(" by ")[0] for _, text in lines] == [
        "Comment on PR #1 avcodec/foo: fix bar", "Comment on PR #2 avcodec/foo: fix bar"]


def test_major_events_reach_both_channels(monkeypatch, tmp_path):
    async def scenario(client):
        client.use_color = True
        client.handle_pr_issue_opened({
            "repository": {"full_name": "FFmpeg/other"},
            "sender": {"username": "alice"},
            "pull_request": {"number": 7, "title": "title", "html_url": "https://forge.example/FFmpeg/other/pulls/7"},
        }, "opened")

    lines, _ = asyncio.run(run_bot(monkeypatch, tmp_path, [], scenario))
    text = "[FFmpeg/other] PR \x0307#7\x0f \x0303opened\x0f by \x0310a⁠lice\x0f: title https://s.example/1"
    assert lines == [("#all", text), ("#major", text)]


def forgejo_request(client, event, payload, secret=None):
    body = json.dumps(payload).encode()
    headers = {"X-Forgejo-Event": event}
    if secret:
        headers["X-Forgejo-Signature"] = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()

    async def read():
        return body

    return client.sendfjmsg(SimpleNamespace(headers=headers, read=read))


def run(ref, status, event="push"):
    return {"run": {
        "repository": {"full_name": "FFmpeg/FFmpeg"}, "workflow_id": "test.yml", "prettyref": ref, "event": event,
        "status": status, "commit_sha": "0123456789", "title": "title",
        "html_url": "https://forge.example/FFmpeg/FFmpeg/actions/runs/1"}}


def test_ci_is_posted_when_its_status_changes(monkeypatch, tmp_path):
    async def scenario(client):
        for event, status in (("success", "success"), ("failure", "skipped"), ("failure", "failure"),
                              ("failure", "failure"), ("failure", "cancelled"), ("success", "success"),
                              ("success", "success")):
            await forgejo_request(client, f"action_run_{event}", run("master", status))
        await forgejo_request(client, "action_run_success", run("other", "success"))
        await forgejo_request(client, "action_run_failure", run("#5", "failure", "pull_request"))
        client.post_pr_ci = True
        await forgejo_request(client, "action_run_failure", run("#5", "failure", "pull_request"))

    lines, _ = asyncio.run(run_bot(monkeypatch, tmp_path, [], scenario))
    assert lines == [
        ("#all", "[master] CI failed in test.yml for 0123456: title https://s.example/1"),
        ("#major", "[master] CI failed in test.yml for 0123456: title https://s.example/1"),
        ("#all", "[master] CI passing again in test.yml for 0123456: title https://s.example/1"),
        ("#major", "[master] CI passing again in test.yml for 0123456: title https://s.example/1"),
        ("#all", "[#5] CI failed in test.yml for 0123456: title https://s.example/1"),
    ]


def test_reviews_are_posted_and_unsigned_requests_refused(monkeypatch, tmp_path):
    review = {
        "action": "reviewed",
        "repository": {"full_name": "FFmpeg/FFmpeg"},
        "sender": {"username": "alice"},
        "pull_request": {"number": 7, "title": "title\r\nQUIT", "html_url": "https://forge.example/FFmpeg/FFmpeg/pulls/7"},
    }

    monkeypatch.setenv("FORGEJO_WEBHOOK_SECRET", "secret")

    async def scenario(client):
        await forgejo_request(client, "pull_request_approved", review, "secret")
        await forgejo_request(client, "pull_request_rejected", review, "secret")
        for secret in (None, "wrong"):
            with pytest.raises(web.HTTPForbidden):
                await forgejo_request(client, "pull_request_approved", review, secret)

    lines, _ = asyncio.run(run_bot(monkeypatch, tmp_path, [], scenario))
    assert [text for channel, text in lines if channel == "#major"] == [
        "PR #7 approved by a⁠lice: title QUIT https://s.example/1",
        "PR #7 rejected by a⁠lice: title QUIT https://s.example/1"]


def test_short_links_persist(tmp_path):
    # TEST_SHORTLINK_DB is the SQLAlchemy URL of an empty database to test instead of sqlite
    path = os.getenv("TEST_SHORTLINK_DB", str(tmp_path / "links.sqlite"))
    long_url = "https://forge.example/FFmpeg/FFmpeg/pulls/1#issuecomment-1"
    links = ShortLinks(path, "https://s.example/")
    assert links.shorten(long_url) == "https://s.example/1"
    assert links.shorten("https://a.example/") == "https://a.example/"
    for _ in range(40):
        last = links.shorten(long_url + "x" * _)
    links = ShortLinks(path, "https://s.example/")
    assert links.shorten(long_url) == "https://s.example/1"
    assert last == "https://s.example/15"
    assert links.resolve("15") == long_url + "x" * 39
    assert links.resolve("zz") is None
    assert links.resolve("!") is None
    assert links.resolve("z" * 12) is None
    assert links.resolve("z" * 14) is None
    assert links.shorten(long_url.upper()) == "https://s.example/16"
