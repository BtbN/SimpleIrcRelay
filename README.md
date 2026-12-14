# SimpleIrcRelay

Posts Forgejo, Trac and Slack-style notifications to IRC.

## Usage

    pip install .
    IRC_CHANNEL='#mychannel' simpleircrelay

The bot is configured through environment variables and listens on
`IRC_HTTP_HOST:IRC_HTTP_PORT` for

| request | source |
|---|---|
| `POST /forgejo` | Forgejo webhook of type Forgejo |
| `POST /slack` | webhook of type Slack |
| `PUT /message` | text to post, used by the Trac plugin `simpleircrelay.module` (option `irc_relay_url` in `[notification]`) |

Keep this port private, only `/forgejo` can check who sent a request.

## Events

| kind | posted when |
|---|---|
| `opened`, `reopened`, `closed`, `merged` | an issue or pull request changes state |
| `approved`, `rejected` | a pull request is reviewed |
| `comment` | an issue or pull request is commented |
| `push`, `tag` | commits or a tag are pushed |
| `ci_failure`, `ci_recovered` | a workflow run for a push fails or succeeds and the run before it did the opposite |
| `pr_ci_failure`, `pr_ci_recovered` | the same for a pull request, needs `IRC_PR_CI=true` |
| `message`, `slack` | a request to `/message` or `/slack` arrives |

The Forgejo webhook has to send these events, for reviews and CI these
are its triggers for pull request reviews and for action run failure and
success. The CI status is forgotten when the bot restarts. Later
comments on the same issue or pull request are held back and posted as
one line every `IRC_COMMENT_INTERVAL` seconds.

## Configuration

| variable | default | |
|---|---|---|
| `IRC_SERVER`, `IRC_PORT` | `irc.libera.chat`, `+6697` | a `+` before the port enables TLS |
| `IRC_NICK` | `FFTrac` | |
| `IRC_CHANNEL` | `#testmybot` | receives everything |
| `IRC_MAJOR_CHANNEL` | | second channel, receives only `IRC_MAJOR_EVENTS` |
| `IRC_MAJOR_EVENTS` | all kinds but `comment` and `pr_ci_*` | comma separated kinds |
| `IRC_HTTP_HOST`, `IRC_HTTP_PORT` | `localhost`, `8787` | |
| `FORGEJO_WEBHOOK_SECRET` | | secret of the Forgejo webhook, unsigned requests are refused |
| `IRC_COMMENT_INTERVAL` | `900` | |
| `IRC_HIDE_REPO` | | repository whose name is left out of the messages |
| `IRC_COLOR` | `false` | `true` colorizes the messages |
| `IRC_PR_CI` | `false` | |
| `IRC_STARTUP_TIMEOUT` | `60` | seconds to wait for joining the channels |
| `IRC_KEEPALIVE_INTERVAL`, `IRC_KEEPALIVE_TIMEOUT` | `60`, `30` | seconds between pings, and to wait for their reply |

### Comment summaries

With `OPENAI_API_KEY` set, every comment is posted as one line with a
summary written by an OpenAI model. The model also decides if a comment
is posted to `IRC_MAJOR_CHANNEL`. The comment, the description of the
issue or pull request and the last lines posted to IRC are sent to
OpenAI. Comments of private repositories and comments the model failed
on are posted without summary.

| variable | default | |
|---|---|---|
| `OPENAI_API_KEY` | | needs the permission to write to the Responses API |
| `OPENAI_MODEL` | `gpt-6-luna` | |
| `OPENAI_BASE_URL` | `https://api.openai.com/v1` | |
| `IRC_COMMENT_MAX_LENGTH` | `300` | characters of the line |

### Short links

With `IRC_SHORTLINK_URL` set, links longer than that prefix followed
by a short id are replaced by it. Requests to it have to be forwarded to
`IRC_SHORTLINK_HOST:IRC_SHORTLINK_PORT`.

| variable | default | |
|---|---|---|
| `IRC_SHORTLINK_URL` | | for example `https://example.org/l/` |
| `IRC_SHORTLINK_HOST`, `IRC_SHORTLINK_PORT` | `localhost`, `8788` | |
| `IRC_SHORTLINK_DB` | `shortlinks.sqlite` | sqlite file of the links, or a [SQLAlchemy URL](https://docs.sqlalchemy.org/en/20/core/engines.html#database-urls) like `mariadb+pymysql://user:password@host/database`, the extras `mysql` and `postgresql` install the drivers |

### Mail and CI runners

`SMTP_HOST` enables a mail to `MAIL_TO` for every opened pull request
(`SMTP_PORT`, `SMTP_USER`, `SMTP_PASS`, `SMTP_SSL`, `SMTP_TLS`,
`MAIL_FROM`).

`GHCITOKEN` and `FJCITOKEN` enable dispatching a GitHub workflow for
waiting Forgejo runner jobs (`GHREPO`, `GHCID`, `GHAPIURL`, `FJLABELS`,
`FJACTID`, `FJURL`).
