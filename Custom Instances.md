# Custom Instances

How to set up, run and take down a custom instance.

Customers buy an instance and fill in its details on the main dashboard. You deploy it by hand, then mark it as
deployed on the [admin page](https://dashboard.suggestions.gg/stripe/custom_instances/admin), which is under Extra >
Manage Custom Instances in the sidebar.

The docker stack runs one of each of these, shared by every instance:

- Postgres
- Redis

Each instance gets:

- A postgres database
- A redis database number
- An Infisical folder
- A web container
- A SAQ container
- A bot container
- A Cloudflare Tunnel hostname

These placeholders are used throughout:

| Placeholder | What it is                                                                                                                | Example          |
|-------------|---------------------------------------------------------------------------------------------------------------------------|------------------|
| `XXX`       | Your own name for the instance. Start with a letter, then lowercase letters, numbers and underscores only. Never changes. | `acme`           |
| `ADDRESS`   | The dashboard address the customer chose. Shown on the admin page.                                                        | `acme-dashboard` |
| `PORT`      | A port no other instance uses.                                                                                            | `2500`           |
| `N`         | A redis database number no other instance uses, from 0 to 99.                                                             | `3`              |

## First time setup

This only needs doing once.

### Encryption key

What customers give us is encrypted with a public key, so the server can't read it back. Make the pair on your own
machine:

```shell
uv run python custom_instance_secrets.py generate private.key
```

- Back up `private.key` and keep it off the server. Without it, nothing customers have given us can be read.
- Set the printed `CUSTOM_INSTANCE_PUBLIC_KEY` as an environment variable on the **main** web container. Its dashboard
  won't start without it. Custom instances don't need it.

### Cloudflare Turnstile

Add `suggestions.bot` to the hostnames the Turnstile widget allows, as every instance shares it.

### Base docker

```yaml
x-shared-variables: &common-variables
  POSTGRES_HOST: suggestions_custom_db
  POSTGRES_USER: suggestions_custom_db_user
  POSTGRES_PASSWORD: password
  POSTGRES_PORT: 2403
  INFISICAL_ID: change-me
  INFISICAL_SECRET: change-me
  INFISICAL_PROJECT_ID: change-me
  INFISICAL_SLUG: prod
  SITE_NAME: Suggestions
  REQUIRE_MFA: 1
  HAS_IMPLEMENTED_OAUTH: 1
  USE_CF_TURNSTILE: 1
  TRUSTED_PROXIES: 1
  DONT_SEND_EMAILS: 1
  IS_CUSTOM_BOT: "1"
  ENABLE_FREE_GUILD_PREMIUM: "1"
  ENABLE_FREE_USER_PREMIUM: "1"
  ENABLE_CUSTOM_NAME_AND_AVATARS: "1"


services:
  suggestions_custom_redis:
    image: redis:8.4.0-alpine
    container_name: "suggestions_custom_redis"
    restart: unless-stopped
    ports:
      - '127.0.0.1:2402:2402'
    command: redis-server --port 2402 --databases 100 --save 20 1 --loglevel warning --requirepass password
    volumes:
      - cache:/data
    deploy:
      resources:
        limits:
          cpus: '2'
          memory: 2G
        reservations:
          cpus: '0.5'
          memory: 256M
  suggestions_custom_db:
    image: postgres:17
    container_name: "suggestions_custom_db"
    command: -p 2403
    restart: unless-stopped
    ports:
      - "127.0.0.1:2403:2403"
    environment:
      PGDATA: /var/lib/postgresql/data/pgdata
      POSTGRES_DB: suggestions_custom_db
      POSTGRES_USER: suggestions_custom_db_user
      POSTGRES_PASSWORD: password
    volumes:
      - .db:/var/lib/postgresql/data
    deploy:
      resources:
        limits:
          cpus: '5'
          memory: 6G
        reservations:
          cpus: '1'
          memory: 1G

volumes:
  cache:
    driver: local

networks:
  default:
    external: true
    name: spook
```

Redis only has 16 databases unless told otherwise, which is what `--databases 100` is for.

## Deploying an instance

You will get a "Custom Instance Ready To Deploy" notification once a customer submits their details. The instance shows
under "Waiting on you" on the admin page as "Setting up".

### 1. Decrypt their details

Open "Encrypted details" on the admin page and copy all of it. On your own machine run the following, then paste it in:

```shell
uv run python custom_instance_secrets.py decrypt private.key
```

### 2. Add them to Infisical

Make a folder called `customs-XXX` at the root of the project, in the same environment as `INFISICAL_SLUG`. Add the
three secrets just as they were printed:

- `BOT_TOKEN`
- `OAUTH_DISCORD_CLIENT_ID`
- `OAUTH_DISCORD_CLIENT_SECRET`

The folder name has to match the `CLUSTER_NAME` used below. Everything else comes from the root of the project, which
all instances share.

### 3. Create the database

From within portainer, open a console on the postgres container:

```shell
psql -U suggestions_custom_db_user -d suggestions_custom_db -p 2403 -c 'CREATE DATABASE XXX;'
psql -U suggestions_custom_db_user -d suggestions_custom_db -p 2403 -c '\l'
```

Then add it to Databasus so it gets backed up.

### 4. Point the address at it

In Cloudflare, add `ADDRESS.suggestions.bot` as a public hostname on the tunnel, going to the instance's web container
on `PORT`.

### 5. Start the containers

Add these under `services` in the stack above. The web and bot containers run migrations when they start.

```yaml
  suggestions_XXX_web:
    container_name: "suggestions_XXX_web"
    image: ghcr.io/suggestionsbot/v4_suggestions_web:master
    restart: unless-stopped
    ports:
      - "127.0.0.1:PORT:PORT"
    depends_on:
      - suggestions_custom_db
      - suggestions_custom_redis
    environment:
      <<: *common-variables
      SERVING_DOMAIN: "ADDRESS.suggestions.bot"
      PORT: PORT
      POSTGRES_DB: XXX
      REDIS_URL: "redis://default:password@suggestions_custom_redis:2402/N"
      CLUSTER_NAME: XXX
    deploy:
      resources:
        limits:
          cpus: '1'
          memory: 275M
  suggestions_XXX_saq:
    container_name: "suggestions_XXX_saq"
    image: ghcr.io/suggestionsbot/v4_suggestions_saq:master
    restart: unless-stopped
    depends_on:
      - suggestions_custom_redis
      - suggestions_XXX_web
    environment:
      <<: *common-variables
      CLUSTER_NAME: XXX
      POSTGRES_DB: XXX
      SERVING_DOMAIN: "ADDRESS.suggestions.bot"
      REDIS_URL: "redis://default:password@suggestions_custom_redis:2402/N"
    deploy:
      resources:
        limits:
          cpus: '1'
          memory: 275M
  suggestions_XXX_bot:
    container_name: "suggestions_XXX_bot"
    image: ghcr.io/suggestionsbot/v4_suggestions_bot:master
    restart: unless-stopped
    depends_on:
      - suggestions_custom_db
      - suggestions_custom_redis
    environment:
      <<: *common-variables
      CLUSTER_NAME: XXX
      TOTAL_SHARDS: "1"
      SHARDS_PER_CLUSTER: "10"
      SYNC_APPLICATION_COMMANDS: "1"
      POSTGRES_DB: XXX
      SERVING_DOMAIN: "ADDRESS.suggestions.bot"
      REDIS_URL: "redis://default:password@suggestions_custom_redis:2402/N"
    deploy:
      resources:
        limits:
          cpus: '1'
          memory: 325M
```

### 6. Check it works

- `https://ADDRESS.suggestions.bot/health` should say `ok` for everything. The bot can take a minute to show up.
- Sign in to the dashboard with Discord. This checks the customer added their redirect, and Ethan is made an admin on
  every instance when signing in this way.

If Discord says "Invalid OAuth2 redirect_uri", ask the customer to add this under Redirects on their application's
OAuth2 page:

```text
https://ADDRESS.suggestions.bot/auth/oauth/discord/authorize
```

### 7. Bring their settings over

Skip this if the admin page has no "Export settings" button, as they didn't choose any guilds.

1. Click "Export settings" on the main dashboard's admin page.
2. On the instance's own dashboard, go to Extra > Import Guild Settings and upload the file.
3. Delete the file.

Importing replaces whatever settings those guilds already have on the instance, so only do this before the customer
starts using it.

### 8. Mark it as deployed

Click "Mark deployed" on the admin page. It checks `/health` first, and won't go ahead if anything is wrong. The bot
then DMs the customer their dashboard link. If that fails you will be told, so message them yourself.

## Changing an instance

Customers can't change anything once they submit. If they ask to, such as after resetting their token:

1. Click "Reopen" on the admin page. The instance keeps running in the meantime.
2. Once they submit again, decrypt their details and update the Infisical folder.
3. If the address changed, add the new tunnel hostname and update `SERVING_DOMAIN`. The admin page shows where it is
   still running.
4. Recreate all three containers, as secrets are only read when they start.
5. Click "Mark deployed", then remove the old tunnel hostname if there is one.

## Updating instances

Images are built whenever something is pushed to master. Pull the new images and recreate all three containers for each
instance.

Instances behind the main bot show under "Waiting on you" with "needs updating to" and the version. This clears within
five minutes of being updated.

## When something is down

The main bot checks each deployed instance every five minutes. You get a "Custom Instance Down" notification after three
failed checks in a row.

| Problem shown                      | Where to look                                                                             |
|------------------------------------|-------------------------------------------------------------------------------------------|
| `bot down`                         | Bot container logs. The customer may have reset their token.                              |
| `saq down`                         | SAQ container logs.                                                                       |
| `postgres down` or `redis down`    | The shared containers, then `POSTGRES_DB` and `REDIS_URL`.                                |
| `can't reach /health`              | Web container logs, then the tunnel hostname.                                             |
| `got HTTP ... from something else` | Cloudflare answered instead. Check the tunnel, and that nothing is challenging `/health`. |

## Taking an instance down

### They stopped paying

The instance shows as "Expired" under "Waiting on you". You don't get a notification for this one, as they can still
pay. Leave it running and it will go back to "Live" once they do.

If they don't, Stripe cancels the subscription once it runs out of retries. Follow the steps below when that happens.

To stop it sooner, stop its three containers, keep the database and click "Mark taken down". If they pay after that, you
will get a "Custom Instance Paid For Again" notification. Start the containers and click "Mark deployed".

### The subscription ended

You will get a "Custom Instance Ended" notification, and the instance shows as "Ended".

1. Remove its three containers from the stack.
2. Remove the tunnel hostname.
3. Delete the `customs-XXX` folder in Infisical.
4. Remove it from Databasus.
5. Delete its database, from the postgres container. This can't be undone:

    ```shell
    psql -U suggestions_custom_db_user -d suggestions_custom_db -p 2403 -c 'DROP DATABASE XXX;'
    ```

6. Clear its redis database so the number can be used again, from the redis container. Double check `N` first:

    ```shell
    redis-cli -p 2402 -a password -n N FLUSHDB
    ```

7. Click "Remove" on the admin page. This deletes our record and their stored details.

## Text for users

```text
You can purchase a custom instance here: https://dashboard.suggestions.gg/stripe/customs/checkout

Once that's done, head to https://dashboard.suggestions.gg/stripe/custom_instances and it will walk you through creating your bot and giving us what we need. Please only enter your token there, never send it to us in Discord.

We will message you once it's ready!
```

To invite their bot, using their client ID:

```text
https://discord.com/oauth2/authorize?client_id=CLIENT_ID&permissions=395137379328&integration_type=0&scope=bot+applications.commands
```