# MkElite members (test)

Players log in with Discord or Patreon. Their role or paid tier decides what is unlocked:

| Tier | Unlocks |
|---|---|
| Free (no subscription) | the free features |
| Basic | the Basic features |
| Elite | everything |

It is separate from every other script. No server loads it until you add it, and while the mode is `test` only testers see anything.

- `members/elite_members.py`: the login service. It holds the keys and decides the tier.
- `elite_members` (repo root): the in-game test panel, **Ctrl+Shift+U**.

## Cars that need a tier

Everybody can join in any car. A car above the player's tier stays parked and shows a login window; it unlocks the moment he has the tier. Set the cars in the script's section of `csp_extra_options.ini` (folder names, comma between):

```ini
MEMBERS_BASIC_CARS = 'MKELITE_honda_nsx_StreetLegends'
MEMBERS_ELITE_CARS = 'sayrx_mustang_darkhorse_blackedout'
```

Cars not listed are free. Elite can drive the Basic cars too. These two are also the default if the lines are missing. In `test` mode only testers' cars are locked. If the login service can't be reached when somebody joins, nothing is locked. The lock runs in the player's game, so somebody who changes his own files can get around it.

## Install on the Ubuntu server

```bash
curl -fsSL https://raw.githubusercontent.com/mkelitex/elitehub/main/members/install.sh | sudo bash
```

It asks for your driver name, starts the service on port **8096**, runs the self test, and prints the lines for `csp_extra_options.ini` of your test server. Run the same command again to update.

## Real Discord and Patreon logins

Test logins work without this. For real ones, run `sudo elite-members setup`. It shows the redirect address to paste at each site and asks for:

- **Discord** (https://discord.com/developers/applications): Client ID, Client Secret, your server ID, and the role IDs for Basic and Elite.
- **Patreon** (https://www.patreon.com/portal/registration/register-clients, API version 2): Client ID, Client Secret, and once the Creator's Access Token, so you can pick your tiers from a list.

Type the secrets only there. They are stored in `/opt/elite-members/config.json`, readable by the service only. Never put them in this repo: it is public.

## Commands

```bash
sudo elite-members status
sudo elite-members selftest                 # every login case with pretend accounts
sudo elite-members check                    # are the real keys right?
sudo elite-members tester add "Driver name" # or a Steam ID; "remove" takes it away
sudo elite-members players
sudo elite-members logout "Driver name"
sudo elite-members features
sudo elite-members feature drift_smoke elite "Drift smoke"
sudo elite-members mode test                # testers only; "live" = everybody, "off" = nobody
```

## Good to know

- A login stays valid. The tier is looked up again every 6 hours, so an ended subscription is noticed by itself.
- If Discord or Patreon is down, everybody keeps their tier for up to 3 days.
- One Discord or Patreon account counts for one player at a time.
- **Before going live:** put the service behind a domain with HTTPS and set it with `sudo elite-members url https://...`. On plain `http://` the login token travels unencrypted.
- Someone who changes their own game files can fake an unlock on their own PC. Things that must stay paid (files, server actions) have to be handed out by a server that checks the tier.

Remove it: `sudo systemctl disable --now elite-members && sudo rm -r /opt/elite-members /usr/local/bin/elite-members /etc/systemd/system/elite-members.service`
