#!/usr/bin/env python3

from aiohttp import web
import aiohttp
import aiosmtplib
from email.header import Header
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate
from cachetools import TTLCache

import irc.client
import irc.client_aio

import asyncio
import contextvars
import hashlib
import hmac
import json
from collections import deque
import html
import signal
import sys
import os
import re
from urllib.parse import quote

from simpleircrelay.shortlinks import ShortLinks
from simpleircrelay.summarizer import CommentContext, summarize_comment

PRIVATE_REPOSITORY = contextvars.ContextVar('private_repository', default=False)


LINK_WITH_DESC = re.compile(r'<([^|>]+)\|([^>]+)>')
BARE_LINK = re.compile(r'<([^|>]+)>')
MAX_MESSAGE_BYTES = 400
LINE_BREAKS = re.compile(r'[\r\n\0]+')
MAX_TITLE_LENGTH = 60
FORMAT_CODES = re.compile(r'\x03\d\d|\x0f')
GREEN, RED, PURPLE, ORANGE, CYAN = 3, 4, 6, 7, 10
ACTION_COLORS = {'opened': GREEN, 'reopened': GREEN, 'closed': RED, 'merged': PURPLE, 'approved': GREEN, 'rejected': RED}
REVIEW_ACTIONS = {'pull_request_approved': 'approved', 'pull_request_rejected': 'rejected'}
CUT_COLOR_CODE = re.compile(r'\x03\d?$')

def cleanup_slack_msg(text):
    def link(match):
        url, desc = match.group(1), match.group(2)
        if "/src/branch/" in url:
            return desc
        return f"{desc} ({url})"
    text = LINK_WITH_DESC.sub(link, text)
    text = BARE_LINK.sub(r'\1', text)
    text = html.unescape(text)
    return text


def noping(username):
    return f"{username[0:1]}\u2060{username[1:]}"


class AioSimpleIRCClient(irc.client_aio.AioSimpleIRCClient):
    def __init__(self, channel, major_channel, http_host, http_port):
        super().__init__()
        self.channel = channel
        self.major_channel = major_channel
        self.major_events = {kind.strip() for kind in os.getenv("IRC_MAJOR_EVENTS", "message,slack,opened,reopened,closed,merged,approved,rejected,tag,push,ci_failure,ci_recovered").split(",")}
        self.pending_joins = 2 if major_channel else 1
        self.hidden_repo = os.getenv("IRC_HIDE_REPO")
        self.forgejo_secret = os.getenv("FORGEJO_WEBHOOK_SECRET")
        self.post_pr_ci = os.getenv("IRC_PR_CI", "false").lower() == "true"
        self.ci_failing = TTLCache(maxsize=10000, ttl=60*60*24*30)
        self.use_color = os.getenv("IRC_COLOR", "false").lower() == "true"
        self.openai_api_key = os.getenv("OPENAI_API_KEY")
        self.openai_model = os.getenv("OPENAI_MODEL", "gpt-6-luna")
        self.openai_base_url = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
        self.comment_max_length = int(os.getenv("IRC_COMMENT_MAX_LENGTH", "300"))
        self.summary_lock = asyncio.Lock()
        self.unsummarized_comments = {}
        self.posted_lines = deque(maxlen=10)
        self.short_links = None
        if "IRC_SHORTLINK_URL" in os.environ:
            self.short_links = ShortLinks(os.getenv("IRC_SHORTLINK_DB", "shortlinks.sqlite"), os.environ["IRC_SHORTLINK_URL"])

        self.http_host = http_host
        self.http_port = http_port
        self.is_setup = False

        self.future = None
        self.exit_code = 0

        self.pr_merge_sha_cache = TTLCache(maxsize=10, ttl=30)
        self.handled_jobs_cache = TTLCache(maxsize=10000, ttl=60*60*3)
        self.ci_check_tasks = []
        self.ci_check_lock = asyncio.Lock()
        self.comment_buckets = {}
        self.comment_bucket_interval = int(os.getenv("IRC_COMMENT_INTERVAL", "900"))
        self.startup_timeout = int(os.getenv("IRC_STARTUP_TIMEOUT", "60"))
        self.keepalive_interval = int(os.getenv("IRC_KEEPALIVE_INTERVAL", "60"))
        self.keepalive_timeout = int(os.getenv("IRC_KEEPALIVE_TIMEOUT", "30"))
        self.stop_event = asyncio.Event()
        self.pong_event = asyncio.Event()

    async def run(self, server, port, nick, ssl):
        try:
            await self.connection.connect(server, port, nick, connect_factory=irc.connection.AioFactory(ssl=ssl))
        except irc.client.ServerConnectionError as e:
            print(e)
            return 1

        async def startup_watchdog():
            await asyncio.sleep(self.startup_timeout)
            if not self.is_setup:
                print(f"Startup timed out after {self.startup_timeout}s")
                self.exit_code = 1
                self.stop_event.set()

        watchdog = asyncio.create_task(startup_watchdog())

        try:
            await self.stop_event.wait()
        finally:
            watchdog.cancel()
            self.connection.disconnect()
            if self.future:
                await self.future

        return self.exit_code

    def on_welcome(self, con, event):
        print("Connected!")
        con.join(self.channel)
        if self.major_channel:
            con.join(self.major_channel)

    def on_join(self, con, event):
        if event.source.nick != con.get_nickname():
            return
        self.pending_joins -= 1
        if self.pending_joins:
            return
        print("Joined!")
        self.future = asyncio.create_task(self.setup_server())

    def on_disconnect(self, con, event):
        print("Disconnected")
        self.stop_event.set()

    def on_pong(self, con, event):
        self.pong_event.set()

    async def keepalive(self):
        while True:
            await asyncio.sleep(self.keepalive_interval)
            self.pong_event.clear()
            self.connection.ping("keepalive")
            try:
                await asyncio.wait_for(self.pong_event.wait(), timeout=self.keepalive_timeout)
            except asyncio.TimeoutError:
                print("IRC keepalive timeout, disconnecting")
                self.connection.disconnect("Ping timeout")
                return

    async def shutdown(self):
        print("Shutting down...")
        for task, msg in self.unsummarized_comments.items():
            if not task.done():
                task.cancel()
                self.post_unsummarized_comment(msg)
        self.flush_comment_buckets()
        self.connection.disconnect()

    def flush_comment_buckets(self):
        for key, bucket in list(self.comment_buckets.items()):
            if bucket['task']:
                bucket['task'].cancel()
            if bucket['count'] > 0:
                self.post_comment_summary(key, bucket)
        self.comment_buckets.clear()

    async def setup_server(self):
        if self.is_setup:
            return

        try:
            self.app = web.Application()
            self.app.router.add_put("/message", self.sendmsg)
            self.app.router.add_post("/slack", self.sendslackmsg)
            self.app.router.add_post("/forgejo", self.sendfjmsg)

            print("Setting up runner...")

            self.runner = web.AppRunner(self.app)
            await self.runner.setup()

            print("Setting up site...")

            self.site = web.TCPSite(self.runner, self.http_host, self.http_port)
            await self.site.start()

            if self.short_links:
                link_app = web.Application()
                link_app.router.add_get("/{link_id}", self.redirect_short_link)
                self.link_runner = web.AppRunner(link_app)
                await self.link_runner.setup()
                await web.TCPSite(self.link_runner, os.getenv("IRC_SHORTLINK_HOST", "localhost"), int(os.getenv("IRC_SHORTLINK_PORT", "8788"))).start()

            asyncio.create_task(self.periodic_ci_check())
            asyncio.create_task(self.keepalive())

            loop = asyncio.get_running_loop()
            for sig in (signal.SIGTERM, signal.SIGINT):
                loop.add_signal_handler(sig, lambda: asyncio.create_task(self.shutdown()))

            print("Setup done")
            self.is_setup = True
        except Exception as e:
            print(e)
            self.exit_code = 1
            self.stop_event.set()

    def post(self, msg, kind, url=None, major=False):
        link = f" {url}" if url else ''
        msg = msg.encode()[:max(0, MAX_MESSAGE_BYTES - len(link.encode()))].decode(errors='ignore')
        msg = LINE_BREAKS.sub(' ', CUT_COLOR_CODE.sub('', msg) + link)
        print("Posting message: " + msg)
        if not PRIVATE_REPOSITORY.get():
            self.posted_lines.append(FORMAT_CODES.sub('', msg))
        self.connection.privmsg(self.channel, msg)
        if self.major_channel and (major or kind in self.major_events):
            self.connection.privmsg(self.major_channel, msg)

    def color(self, code, text):
        return f"\x03{code:02}{text}\x0f" if self.use_color else text

    def number(self, issue_number):
        return self.color(ORANGE, f"#{issue_number}")

    def user(self, username):
        return self.color(CYAN, noping(username))

    def tag(self, repo_name, ref=None):
        label = ':'.join(filter(None, (repo_name if repo_name != self.hidden_repo else None, ref)))
        return f"[{label}] " if label else ''

    def shorten(self, url):
        if not self.short_links:
            return url
        try:
            return self.short_links.shorten(url)
        except Exception as e:
            print(f"Failed to shorten link: {type(e).__name__}: {e}")
            return url

    async def redirect_short_link(self, req):
        url = self.short_links.resolve(req.match_info["link_id"])
        if not url:
            raise web.HTTPNotFound()
        raise web.HTTPFound(url)

    async def sendmsg(self, req):
        msg = await req.text()
        self.post(msg, 'message')
        return web.Response()

    async def sendslackmsg(self, req):
        msg = await req.json()
        text = cleanup_slack_msg(msg["text"])
        self.post(text, 'slack')
        return web.Response()

    async def sendfjmsg(self, req):
        body = await req.read()
        if self.forgejo_secret:
            signature = hmac.new(self.forgejo_secret.encode(), body, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(signature.encode(), req.headers.get("X-Forgejo-Signature", "").encode(errors='surrogateescape')):
                raise web.HTTPForbidden()

        event_type = req.headers.get("X-Forgejo-Event", "")
        if not event_type:
            event_type = req.headers.get("X-GitHub-Event", "")

        if not event_type:
            raise web.HTTPBadRequest()

        msg = json.loads(body)
        repository = msg.get("repository") or (msg.get("run") or {}).get("repository") or {}
        PRIVATE_REPOSITORY.set(repository.get("private", False))
        action = msg.get("action", "")

        if event_type == "pull_request" and action == "opened":
            self.launch_delayed_ci()
            self.handle_pr_issue_opened(msg, action)
            if "SMTP_HOST" in os.environ:
                asyncio.create_task(self.send_pr_email(msg))
        elif event_type == "pull_request" and action == "reopened":
            self.handle_pr_issue_opened(msg, action)
        elif event_type == "pull_request" and action == "synchronized":
            self.launch_delayed_ci()
        elif event_type == "pull_request" and action == "closed":
            self.handle_pr_issue_closed(msg)
        elif event_type in REVIEW_ACTIONS:
            self.handle_pr_issue_opened(msg, REVIEW_ACTIONS[event_type])
        elif event_type == "issues" and action == "opened":
            self.handle_pr_issue_opened(msg, action)
        elif event_type == "issues" and action == "reopened":
            self.handle_pr_issue_opened(msg, action)
        elif event_type == "issues" and action == "closed":
            self.handle_pr_issue_closed(msg)
        elif event_type == "issue_comment" and action == "created":
            self.handle_issue_comment(msg)
        elif event_type == "create":
            self.handle_create(msg)
        elif event_type == "push":
            self.launch_delayed_ci()
            self.handle_push(msg)
        elif event_type in ("action_run_failure", "action_run_success"):
            self.handle_action_run(msg, event_type == "action_run_failure")

        return web.Response()

    async def send_pr_email(self, msg):
        try:
            pr = msg['pull_request']
            sender = msg['sender']
            pr_body = pr.get('body', '')
            sender_username = sender['username']
            sender_name = sender.get('full_name', sender_username)
            if not sender_name.strip():
                sender_name = sender_username

            mail_from = os.environ.get("MAIL_FROM", "bot@localhost")
            mail_to = os.environ.get("MAIL_TO", "root@localhost")

            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
                async with session.get(pr['patch_url']) as response:
                    if response.status == 200:
                        patch_content = await response.text()
                    else:
                        patch_content = f"Could not fetch patch content (HTTP {response.status})"

            if sender_name != sender_username:
                sender_display = f"{sender_name} ({sender_username})"
            else:
                sender_display = sender_name

            separator = '\n\n' if pr_body else ''
            email_body = (
                f"PR #{pr['number']} opened by {sender_display}\n"
                f"URL: {pr['html_url']}\n"
                f"Patch URL: {pr['patch_url']}\n\n"
                f"{pr_body}\n"
                f"{separator}{patch_content}"
            )

            msg = MIMEText(email_body, 'plain', 'utf-8')
            msg['From'] = formataddr((str(Header(sender_name, 'utf-8')), mail_from), 'utf-8')
            msg['To'] = mail_to
            msg['Reply-To'] = formataddr((str(Header(sender_name, 'utf-8')), sender['email']), 'utf-8')
            msg['Subject'] = Header(f"[PR] {pr['title']} (PR #{pr['number']})", 'utf-8')
            msg['Date'] = formatdate()

            await aiosmtplib.send(
                msg,
                hostname=os.getenv("SMTP_HOST", "localhost"),
                port=int(os.getenv("SMTP_PORT", "25")),
                username=os.getenv("SMTP_USER", None),
                password=os.getenv("SMTP_PASS", None),
                use_tls=os.getenv("SMTP_SSL", "false").lower() == "true",
                start_tls=(os.getenv("SMTP_TLS", "true").lower() != "false") or None
            )

            print(f"Email sent for PR #{pr['number']}")
        except Exception as e:
            print(f"Failed to send email for PR: {e}")

    def handle_pr_issue_opened(self, msg, action):
        obj = msg.get('pull_request', msg.get('issue', {}))
        repo = msg['repository']
        user = msg['sender']
        issue_type = 'PR' if msg.get('pull_request', None) else 'Issue'

        text = f"{self.tag(repo['full_name'])}{issue_type} {self.number(obj['number'])} {self.color(ACTION_COLORS[action], action)} by {self.user(user['username'])}: {obj['title']}"
        self.post(text, action, self.shorten(obj['html_url']))

    def format_issue_comment_text(self, repo_name, issue_type, issue_number, issue_title, username):
        return f"{self.tag(repo_name)}Comment on {issue_type} {self.number(issue_number)} {issue_title} by {self.user(username)}"

    def handle_issue_comment(self, msg):
        if self.openai_api_key and not msg['repository'].get('private'):
            task = asyncio.create_task(self.post_summarized_comment(msg))
            self.unsummarized_comments[task] = msg
            task.add_done_callback(self.unsummarized_comments.pop)
        else:
            self.post_unsummarized_comment(msg)

    def post_unsummarized_comment(self, msg):
        issue = msg['issue']
        repo = msg['repository']
        user = msg['sender']
        issue_type = 'PR' if msg.get('is_pull', False) else 'Issue'

        key = (repo['full_name'], issue['number'])

        url = self.shorten(msg['comment']['html_url'])

        if key not in self.comment_buckets:
            text = self.format_issue_comment_text(
                repo['full_name'],
                issue_type,
                issue['number'],
                issue['title'],
                user['username'],
            )
            self.post(text, 'comment', url)
            self.comment_buckets[key] = {
                'count': 0,
                'first_url': None,
                'first_user': None,
                'issue_title': issue['title'],
                'issue_type': issue_type,
                'repo_name': repo['full_name'],
                'task': asyncio.create_task(self.process_comment_bucket(key)),
            }
        else:
            bucket = self.comment_buckets[key]
            bucket['count'] += 1
            if bucket['first_url'] is None:
                bucket['first_url'] = url
                bucket['first_user'] = user['username']

    async def post_summarized_comment(self, msg):
        issue = msg['issue']
        repo = msg['repository']
        issue_type = 'PR' if msg.get('is_pull', False) else 'Issue'
        title = issue['title']
        if len(title) > MAX_TITLE_LENGTH:
            title = title[:MAX_TITLE_LENGTH - 1] + '…'
        head = f"{self.tag(repo['full_name'])}{issue_type} {self.number(issue['number'])} {title} | {self.user(msg['sender']['username'])}: "
        url = self.shorten(msg['comment']['html_url'])
        try:
            async with self.summary_lock:
                context = CommentContext(
                    repository=repo['full_name'],
                    is_pull_request=msg.get('is_pull', False),
                    number=issue['number'],
                    title=issue['title'],
                    description=issue.get('body') or '',
                    state=issue.get('state') or '',
                    author=issue['user']['username'],
                    labels=[label['name'] for label in issue.get('labels') or []],
                    recent_irc_lines=list(self.posted_lines),
                    commenter=msg['sender']['username'],
                    comment=msg['comment'].get('body') or '',
                )
                summary = await summarize_comment(
                    context,
                    self.comment_max_length - len(FORMAT_CODES.sub('', f"{head} {url}")),
                    api_key=self.openai_api_key,
                    model=self.openai_model,
                    base_url=self.openai_base_url,
                )
                self.post(f"{head}{summary.summary}", 'comment', url, summary.major)
        except Exception as e:
            print(f"Failed to summarize comment: {type(e).__name__}: {e}")
            self.post_unsummarized_comment(msg)

    async def process_comment_bucket(self, key):
        while True:
            await asyncio.sleep(self.comment_bucket_interval)
            bucket = self.comment_buckets.get(key)
            if not bucket:
                return
            if bucket['count'] == 0:
                self.comment_buckets.pop(key, None)
                return
            self.post_comment_summary(key, bucket)
            bucket['count'] = 0
            bucket['first_url'] = None
            bucket['first_user'] = None

    def post_comment_summary(self, key, bucket):
        if bucket['count'] == 1:
            text = self.format_issue_comment_text(
                bucket['repo_name'],
                bucket['issue_type'],
                key[1],
                bucket['issue_title'],
                bucket['first_user'],
            )
            self.post(text, 'comment', bucket['first_url'])
            return

        s = 's' if bucket['count'] > 1 else ''
        text = f"{self.tag(bucket['repo_name'])}{bucket['count']} new comment{s} on {bucket['issue_type']} {self.number(key[1])} {bucket['issue_title']}"
        self.post(text, 'comment', bucket['first_url'])

    def handle_pr_issue_closed(self, msg):
        obj = msg.get('pull_request', msg.get('issue', {}))
        repo = msg['repository']
        user = msg['sender']
        action = 'merged' if obj.get('merged', False) else 'closed'
        issue_type = 'PR' if msg.get('pull_request', None) else 'Issue'

        if merge_sha := obj.get('merge_commit_sha', ''):
            self.pr_merge_sha_cache[merge_sha] = True

        text = f"{self.tag(repo['full_name'])}{issue_type} {self.number(obj['number'])} {self.color(ACTION_COLORS[action], action)} by {self.user(user['username'])}: {obj['title']}"
        self.post(text, action, self.shorten(obj['html_url']))

    def handle_create(self, msg):
        if msg.get('ref_type') != 'tag':
            return

        repo = msg['repository']
        user = msg['sender']
        tag = msg['ref'].removeprefix('refs/tags/')
        tag_url = f"{repo['html_url']}/src/tag/{quote(tag, safe='')}"
        sha = msg.get('sha', '')[:7]
        sha_text = f" at {sha}" if sha else ''

        text = f"{self.tag(repo['full_name'])}New tag {tag}{sha_text} by {self.user(user['username'])}"
        self.post(text, 'tag', self.shorten(tag_url))

    def handle_push(self, msg):
        # Skip PR merges, as we just announced them as such
        if msg['after'] in self.pr_merge_sha_cache:
            return

        if msg['ref'].startswith('refs/tags/'):
            return

        ref = msg['ref'].removeprefix('refs/heads/')
        repo = msg['repository']

        text = f"{self.tag(repo['full_name'], ref)}{msg['total_commits']} new commit{'s' if int(msg['total_commits']) > 1 else ''} pushed by {self.user(msg['pusher']['username'])}"
        self.post(text, 'push', self.shorten(msg['compare_url']))

    def handle_action_run(self, msg, failed):
        run = msg.get('run', None)
        if not run:
            return
        if failed and run.get('status', '') != 'failure':
            return

        prettyref = run.get('prettyref', '')
        if not prettyref:
            return
        is_pull = prettyref.startswith('#')
        if not (self.post_pr_ci if is_pull else run.get('event', '') == 'push'):
            return

        key = (run['repository']['full_name'], run['workflow_id'], prettyref)
        was_failing = self.ci_failing.get(key)
        self.ci_failing[key] = failed
        if failed == bool(was_failing):
            return

        sha = run.get('commit_sha', '')[:7]
        suffix = f' for {sha}' if sha else ''

        status = self.color(RED, 'CI failed') if failed else self.color(GREEN, 'CI passing again')
        kind = ('pr_' if is_pull else '') + ('ci_failure' if failed else 'ci_recovered')
        text = f"{self.tag(run['repository']['full_name'], prettyref)}{status} in {run['workflow_id']}{suffix}: {run['title']}"
        self.post(text, kind, self.shorten(run['html_url']))

    async def periodic_ci_check(self):
        while True:
            if not len(self.ci_check_tasks):
                self.launch_delayed_ci()
            await asyncio.sleep(60)

    def launch_delayed_ci(self):
        self.ci_check_tasks = [task for task in self.ci_check_tasks if not task.done()]
        if len(self.ci_check_tasks) > 1:
            self.ci_check_tasks.pop().cancel()
        self.ci_check_tasks.append(asyncio.create_task(self.delayed_ci_check()))

    async def delayed_ci_check(self):
        try:
            await asyncio.sleep(20)
            async with self.ci_check_lock:
                await self.check_trigger_ci()
        finally:
            ct = asyncio.current_task()
            if ct in self.ci_check_tasks:
                self.ci_check_tasks.remove(ct)

    async def check_trigger_ci(self):
        GHTOKEN=os.getenv("GHCITOKEN", None)
        GHREPO=os.getenv("GHREPO", "FFmpeg/FFmpeg-CI")
        GHCIID=os.getenv("GHCID", "ci.yml")
        GHAPIURL=os.getenv("GHAPIURL", "https://api.github.com")
        FJTOKEN=os.getenv("FJCITOKEN", None)
        FJLABELS=os.getenv("FJLABELS", "linux-aarch64:aarch64_count,linux-amd64:x86_64_count").split(",")
        FJACTID=os.getenv("FJACTID", "orgs/FFmpeg")
        FJURL=os.getenv("FJURL", "http://forgejo:3000")

        if not GHTOKEN or not FJTOKEN:
            return

        FJLABELMAP = {}
        for label in FJLABELS:
            val = label.split(':', 1)
            FJLABELMAP[val[0]] = val[1] if len(val) > 1 else val[0]

        CICOUNTS={}
        LAUNCHEDJOBS = set()
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
            headers = {
                "Accept": "application/json",
                "Authorization": f"Bearer {FJTOKEN}"
            }
            async with session.get(f"{FJURL}/api/v1/{FJACTID}/actions/runners/jobs?labels={','.join(FJLABELMAP.keys())}", headers=headers) as response:
                if response.status != 200:
                    print(f"Failed to fetch Forgejo runners: {response.status}")
                    return
                data = await response.json()
                if not data or len(data) == 0:
                    print("No jobs to check.")
                    return
                for job in data:
                    if job['status'] != 'waiting' or job['id'] in self.handled_jobs_cache:
                        continue
                    for label in job['runs_on']:
                        if label in FJLABELMAP:
                            CICOUNTS[FJLABELMAP[label]] = CICOUNTS.get(FJLABELMAP[label], 0) + 1
                            LAUNCHEDJOBS.add(job['id'])

            if not CICOUNTS:
                print("No jobs to launch.")
                return

            headers = {
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "Authorization": f"Bearer {GHTOKEN}"
            }
            payload = {
                "ref": "master",
                "inputs": {str(k): str(v) for k, v in CICOUNTS.items()}
            }
            async with session.post(f"{GHAPIURL}/repos/{GHREPO}/actions/workflows/{GHCIID}/dispatches", headers=headers, json=payload) as response:
                if response.status != 204:
                    print(f"Failed to trigger GitHub CI: {response.status} (for {payload})")
                    return
                print(f"GitHub CI triggered: {CICOUNTS} for {LAUNCHEDJOBS}")

        for job_id in LAUNCHEDJOBS:
            self.handled_jobs_cache[job_id] = True


async def async_bot_main():
    server = os.getenv("IRC_SERVER", "irc.libera.chat")
    port = os.getenv("IRC_PORT", "+6697")
    channel = os.getenv("IRC_CHANNEL", "#testmybot")
    major_channel = os.getenv("IRC_MAJOR_CHANNEL")
    nick = os.getenv("IRC_NICK", "FFTrac")

    ssl = port.startswith("+")
    port = int(port.replace("+", ""))

    http_host = os.getenv("IRC_HTTP_HOST", "localhost")
    http_port = int(os.getenv("IRC_HTTP_PORT", "8787"))

    client = AioSimpleIRCClient(channel, major_channel, http_host, http_port)
    return await client.run(server, port, nick, ssl)


def bot_main():
    sys.exit(asyncio.run(async_bot_main()))


if __name__ == "__main__":
    bot_main()
