# Running the hub for a team

One hub is one Python process and one SQLite file on one machine. That suits a team of tens of people and agents,
with many runs and large eval sets; it is not built to spread over several servers. Logging, browsing and reviews
all share the one database, which writes one thing at a time and keeps reads fast.

## Start it

```bash
hub serve --home /srv/research_hub --host 127.0.0.1 --port 6230
```

`--home` (or `HUB_HOME`) holds everything: `hub.sqlite3` and `blobs/`. The first start prints a one-time link
for creating the admin account. If you cannot open that link, create the admin on the server instead:

```bash
hub admin --home /srv/research_hub create ada --email ada@example.org      # asks for a password
```

By default the hub listens on `127.0.0.1` only. To serve other machines, put it behind HTTPS.

## HTTPS

Passwords and keys travel in every request, so anything beyond your own machine needs TLS. Run a reverse proxy
in front and tell the hub about it:

```
# Caddyfile
hub.example.org {
    reverse_proxy 127.0.0.1:6230
}
```

```bash
HUB_TRUST_PROXY=1 HUB_PUBLIC_URL=https://hub.example.org hub serve --home /srv/research_hub
```

`HUB_TRUST_PROXY=1` marks the session cookie `Secure` and reads the client address from `X-Forwarded-For`
(only set it when a proxy you control is the only way to reach the hub: if the hub's own port is reachable too,
anyone can claim any address and slip past the sign-in throttling). On a trusted private network you can
instead run `hub serve --host 0.0.0.0` without TLS; anyone on that network can then observe traffic.

To keep plain HTTP on a trusted network and add HTTPS for everyone else, use the second listener described under
"Phones and laptops outside your network" instead of `HUB_TRUST_PROXY`.

## Phones and laptops outside your network

To open the hub from anywhere without putting it on the internet, put it on a [Tailscale](https://tailscale.com)
network: a private network between the devices your team signs in. People on your own network keep using the
address they have.

On the hub's machine, once:

```bash
hub serve --host 0.0.0.0 --proxy-port 6231        # the hub, with a second port for the HTTPS proxy
curl -fsSL https://tailscale.com/install.sh | sh   # install Tailscale
sudo tailscale up                                  # sign this machine in to your Tailscale network
sudo tailscale set --operator=$USER                # let your user choose what the machine serves
hub remote setup                                   # give the hub a private HTTPS address
```

Once per Tailscale network, an admin of it turns on MagicDNS and "Enable HTTPS" on its
[DNS page](https://login.tailscale.com/admin/dns). The first run then waits a few minutes for the certificate.

`hub remote setup` prints the address, `https://<machine>.<network>.ts.net`, and records it in the hub when you
are signed in as a site admin (`hub login`). If something is missing it says what, and where to fix it: Tailscale
not installed or not signed in, HTTPS certificates not yet enabled for the network (one switch on Tailscale's DNS
page), or this user not allowed to change what the machine serves (`sudo tailscale set --operator=$USER`).
`hub remote status` shows the address and whether the hub answers there; `hub remote off` takes it away.

On each phone or laptop: install the Tailscale app, sign in to the same network, open the address and sign in to
the hub. With Docker, set `HUB_PROXY_PORT=6231` in `.env` and run `hub remote setup` on the host.

How it stays safe:

- Only devices signed in to your Tailscale network can open the address. `hub remote setup` uses Tailscale Serve,
  which is private, and refuses to run while the machine publishes that address with Tailscale Funnel.
- `--proxy-port` is a second listener on `127.0.0.1`, reachable only by a proxy on the same machine. Requests
  arriving there are treated as HTTPS: session cookies are marked `Secure`, browsers are told to stay on HTTPS, and
  the client address comes from `X-Forwarded-For`. The hub's ordinary port ignores those headers, so nobody on
  your network can claim another address.
- A device on the Tailscale network still needs a hub account. Remove a lost device from the network on
  Tailscale's admin page.

Any other HTTPS proxy on the same machine can use the second listener the same way, for example Caddy with
`reverse_proxy 127.0.0.1:6231`, while your own network keeps plain HTTP on the main port.

## Docker

The repository's `docker-compose.yml` works unchanged on any machine with Docker:

```bash
git clone https://github.com/vineeth2309/Research-Hub
cd Research-Hub
docker compose up -d            # builds the image and starts the hub on http://localhost:6230
docker compose logs hub         # prints the one-time link for creating the admin account
```

It restarts by itself after a crash or a reboot (`restart: unless-stopped`; Docker itself must be set to start
at boot, which is the default on most Linux installs). After pulling a new version:
`docker compose build && docker compose up -d` (two steps, so the restart always uses the image just built).

To change anything, copy `.env.example` to `.env` and edit it. `docker-compose.yml` stays as it is.

| In `.env` | Meaning | Default |
|---|---|---|
| `HUB_BIND` | address on the host; `0.0.0.0` lets other machines connect | `127.0.0.1` |
| `HUB_PORT` | port on the host | `6230` |
| `HUB_PUBLIC_URL` | the address people type; used in printed links | `http://localhost:` and `HUB_PORT` |
| `HUB_DATA` | a folder on the host for the data, instead of a Docker volume | the `hub-data` volume |
| `HUB_TRUST_PROXY` | `1` when a reverse proxy terminates HTTPS in front | off |
| `HUB_UPLOAD_GB_PER_DAY` | GB of files each account may upload per day; `0` for no limit | `50` |
| `HUB_MIN_FREE_GB` | uploads stop while the data disk has less free space than this | `2` |
| `HUB_ADMIN_EMAIL`, `HUB_ADMIN_PASSWORD` | create the admin on the first start, with no setup link | not set |
| `HUB_ADMIN_NAME` | that admin's username | from the email |
| `HUB_FIRST_PROJECT` | also create a first project with this slug | not set |

A team hub that other machines can reach, with its data in a folder you can back up, and ready to sign in to.
Create the folder yourself first, so that it belongs to you, then put this in `.env`:

```bash
HUB_BIND=0.0.0.0
HUB_PUBLIC_URL=http://hub.example.org:6230
HUB_DATA=/srv/research_hub
HUB_ADMIN_EMAIL=you@example.org
HUB_ADMIN_PASSWORD=choose-at-least-10-characters
HUB_FIRST_PROJECT=my-project
```

and run `docker compose up -d`.

- The admin settings are read only while the hub has no admin. Change the password after signing in and
  delete those lines from `.env`.
- The hub runs as the owner of the data folder, so a folder you created needs no `chown`. With the default
  volume it runs as the unprivileged `hub` user. The container starts as root only to make that choice.
- `.env` is ignored by git. It can hold a password, so keep it readable by you only (`chmod 600 .env`).
- Commands inside the container: `docker compose exec hub hub admin list`.

## systemd

`deploy/research-hub.service` is a user unit: copy it to `~/.config/systemd/user/`, adjust `HUB_HOME`, then
`systemctl --user enable --now research-hub`.

## Disk

The database is SQLite in WAL mode with `synchronous=NORMAL`: it cannot be corrupted by a crash or a power cut,
but a power cut can lose the last few commits. Reads never write, and "last seen" times are refreshed at most
once a minute, so requests stay fast even when the data folder is on a disk that training jobs keep busy. If
writes are still slow there, put the data folder on a quieter disk.

## Settings

| Variable | Meaning | Default |
|---|---|---|
| `HUB_HOME` | data directory | `~/.research_hub` |
| `HUB_HOST`, `HUB_PORT` | listen address | `127.0.0.1`, `6230` |
| `HUB_PUBLIC_URL` | address people use, for printed links | derived from host and port |
| `HUB_TRUST_PROXY` | `1` behind a TLS reverse proxy | off |
| `HUB_UPLOAD_GB_PER_DAY` | GB of files each account may upload per day; `0` for no limit | `50` |
| `HUB_MIN_FREE_GB` | uploads stop while the data disk has less free space than this | `2` |
| `HUB_ADMIN_EMAIL`, `HUB_ADMIN_PASSWORD`, `HUB_ADMIN_NAME` | first start only: create the admin without the setup link | not set |
| `HUB_FIRST_PROJECT` | first start only: also create a project with this slug | not set |
| `HUB_ACCESS_LOG` | `1` to print every request | off |

Sign-up mode (invitation only, admin approval, or open), who may create projects and the site name are under
**Site admin → Sign-up** in the dashboard.

## Accounts you cannot reach from the dashboard

```bash
hub admin --home /srv/research_hub list
hub admin --home /srv/research_hub reset-password ada     # prints a one-time link
hub admin --home /srv/research_hub set bo --status active # approve; or --status disabled, --admin true
```

These work on the database directly, so they need shell access to the server and nothing else.

## Backups

Stop the hub or use SQLite's online backup, then copy the blobs:

```bash
python3 -c "import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d)" \
    /srv/research_hub/hub.sqlite3 /backup/hub-$(date +%F).sqlite3
rsync -a /srv/research_hub/blobs/ /backup/blobs/
```

Blobs are named by their SHA-256 and never change, so the copy is incremental. To restore, put both back and
start the hub.

Try a restore before you need one: copy the backup into an empty folder, start a second hub on it on another
port (`hub serve --home /tmp/restore-test --port 6299`), and open a run's charts, a sample's image and a review.

`summaries/` next to the database holds packed copies of per-sample results for the Datasets and Samples pages. It
is rebuilt on demand, so it does not need a backup: restore without it and the first requests rebuild what they read.

## Upgrading

Back up, install the new release (`pip install -U research-hub`) and restart. The database records its schema
version: a newer release migrates it on start, and an older release refuses to open a newer database before
writing anything to it. To go back to an older release, reinstall it and restore the backup you took before the
upgrade.

## When someone leaves

- **A person:** remove them from each project under **Members & settings**, or disable the account under
  **Site admin → Accounts**. Their inbox stops showing the project, its files stop loading for them, and the run
  tokens of their training jobs stop working. Disabling also ends their sessions and keys.
- **An agent:** its owner or an admin disables it under **Account → Agents**. Its keys and the run tokens of its
  jobs stop at once. Its runs, comments and notes stay, under its name.

Every one of these changes is in the audit log.
