# AGENTS.md

Guidance for AI agents working on Suggestions v4, a Discord suggestions bot with a web dashboard and background jobs. It
runs in a very large number of guilds, so assume every table and Redis key pattern is big.

## Layout

| Path                                           | What it is                                                                                      |
|------------------------------------------------|-------------------------------------------------------------------------------------------------|
| `bot.py`, `bot/`                               | The Discord bot: Hikari and Lightbulb. Commands in `extensions/`, interaction flows in `menus/` |
| `app.py`, `web/`                               | The dashboard: Litestar, Jinja and Tabler                                                       |
| `shared/saq/`                                  | Background jobs, run by SAQ. Registered and scheduled in `app.py`                               |
| `shared/tables/`, `bot/tables/`, `web/tables/` | Piccolo ORM tables (Postgres)                                                                   |
| `shared/utils/`                                | Helpers used by more than one of the above                                                      |
| `tests/`                                       | Mirrors the above: `test_bot/`, `test_web/`, `test_saq/`                                        |

The bot runs as several clusters, so anything done on startup happens once per cluster. One of them is the primary
cluster, for actions that must only happen once. It is the one with `SYNC_APPLICATION_COMMANDS` turned on, which
currently only controls syncing slash commands.

Customers can also have their own custom instance of the bot. Check `IS_CUSTOM_BOT` for anything that only makes sense
on the main bot, such as the support guild.

## Commands

```
uv sync
uv run pytest .
uv run black <changed files>
uv run ruff check <changed files>
uv run ty check .
```

- Tests need `.env` set up and a Postgres database called `tests`. `docker-compose-dev.yml` has Postgres and Redis.
  `pytest -n auto` works, as each worker gets its own database.
- The repo already has plenty of ruff findings. Don't add new ones, and don't fix or reformat unrelated code in the same
  change.
- Lines are 90 characters at most.
- `make_migrations.sh` creates migrations and `migrate.sh` applies them. Generate migrations, don't write them by hand.
- A whole feature gets one migration per Piccolo app it touches (`bot`, `shared`, `web`). If later changes to the
  feature need another, consolidate: roll back and delete the feature's own migration, then generate it again.
- Never edit or delete a migration that is already on `master`. That is the only time to add a new one on top.

## Working style

- Keep it simple. Make the smallest change that solves the problem, and don't add layers, options or files nobody asked
  for. Extend what exists before creating something alongside it.
- Understand what existing code achieves before replacing it. A slow or odd looking step may be there for a reason, so
  keep the outcome the same or say clearly what changes.
- When asked a question, answer it. Don't change code unless asked to.
- Keep explanations short and in plain words. Lead with the answer.
- When showing code in chat, give the whole function ready to copy and paste, along with its file and any imports. No
  diffs and no `...` placeholders. If a change covers several files, offer one patch file containing everything.
- Say what you ran and what you couldn't. Never claim tests pass if you didn't run them.
- Don't commit or push unless asked. Every push to `master` builds and publishes the production images.
- Ask before adding a dependency.
- Ask whether a new feature should be premium. Don't decide it yourself.
- Leave `VERSION` in `bot/constants.py` alone.
- When finishing a change, give a changelog entry for it in your reply. Say whether the documentation needs adding to
  and what is missing, but leave writing it to the maintainer.

## Code style

- Use clear, descriptive names, such as `rebuild_current_autocomplete_state`. Most helpers here don't have a leading
  underscore.
- Put a blank line after the body of every `if`, `elif`, `else`, `try`, `except`, `finally`, `for`, `while` and `with`.
  That includes between the parts of one block, such as before an `except` or `else`:

  ```python
  try:
      result = await fetch()

  except httpx.HTTPError:
      log.exception("Cannot reach the service")
      return

  if result.is_empty:
      await handle_empty()

  else:
      await handle(result)

  await finish()
  ```
- Comments are short and say why, not what.
- A comment about a block goes inside it, not above it:

  ```python
  if not IS_CUSTOM_BOT:
      # Custom bots aren't in support guild
      await client.load_extensions("bot.extensions.support_guild")
  ```
- Docstrings are optional. When there is one, keep it to a line or two on what the caller needs to know.
- Type hint function signatures.
- Imports inside functions are fine where they avoid a circular import.

## Things to get right

**Failures**

- An outage in something optional must not take down the bot, a job or a page. Catch the specific exception, such as
  `httpx.HTTPError`, log it and carry on. An ntfy timeout has stopped the whole bot from starting before.
- Expect Discord to time out, rate limit or refuse. Handle `hikari.ForbiddenError` and `hikari.NotFoundError` where a
  guild's permissions or channels could be the cause.
- Save unexpected errors with `InternalErrors.persist_error` and show the user its reference, using `utils.error_embed`.
- If a step fails partway, undo what came before it. For example, deleting a suggestion also means removing its sID from
  autocomplete.

**Database**

- Never load a whole table. Use `query_helpers.iterate_over_table`, or query in batches.
- Select only the columns you need, and filter in the query rather than in Python.
- Avoid a query or Redis call per row. Batch them.
- Everything is deployed at once, so migrations don't need to work with the old code.

**Redis**

- Autocomplete sIDs live in three indexes per guild: suggestions, queue and shared. Keep all of them in step.
- The bot updates autocomplete as suggestions are created and cleared. `populate_sid_autocomplete` is the catch all, and
  must both add missing sIDs and remove stale ones.
- Never leave users looking at empty or half filled data while a job runs. Swap it in one transaction.

**SAQ jobs**

- Decorate jobs with `@traced_task`, and register them in `app.py`.
- `before_process` sets a one hour timeout and turns retries off for every job.
- Jobs can overlap or be cut off by a deploy, so they must be safe to run again.

**Dashboard**

- Use Tabler's own components. No custom CSS.
- Use as little JavaScript as possible. Prefer server rendered pages and plain forms.
- The nonce based Content-Security-Policy can't be loosened. Render pages with `html_template`, and put
  `nonce="{{ csp_nonce }}"` on every script and style.
- Reuse the existing templates for showing Discord content.
- Check on the server that the user can manage the guild, on every guild page and form. Hiding a link or button isn't
  enough.
- Suggestions and Queued suggestions should be visible to anyone in the guild. Moderation actions should be locked
  behind manage guild permissions.

**Text shown to users**

- Bot text goes through `localisations.get_localized_string`. Add new strings to `bot/locales/en_GB.json`, never hard
  code them. Other languages fall back to it.

**Telemetry**

- OpenTelemetry goes to Grafana Cloud. Never put emails or other personal details in spans or logs.
- Name spans after the route or job, not the URL. IDs belong in attributes.
- `configure_otel` can be called more than once per process, and must not add a second log handler.

**Settings and secrets**

- A new setting that is secret goes in Infisical and is read with `get_secret`. Anything else is an environment
  variable.
- Never hard code, log or print a secret.

## Tests

- Add tests for behaviour changes and bug fixes. Check that a new test fails without the change.
- Tests use a real Postgres, recreated for every test. Discord is mocked for you by the `discord_rest` fixture.
- Keep a fixture in its test file until a second file needs it, then move it to `conftest.py`.
- Patch names where they are used. `REDIS_CLIENT` is imported by name, so patching `web.constants` doesn't change
  modules that already imported it.
- fakeredis has no autocomplete commands of its own. Use `tests/fake_autocomplete.py`, and don't rely on the order Redis
  returns sIDs in.
- To run a SAQ job in a test, unwrap it first: `await inspect.unwrap(job)({})`.

## Commits and pull requests

- Use scoped commits: `scope: what changed`, in lower case. For example `saq: make autocomplete renewal faster` or
  `oauth: handle timeouts`.
- One topic per commit.
- Fill in the pull request template, including the AI disclosure.