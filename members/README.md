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

## Paid cars

Every car can be on the server; the paid ones only work for people with the tier. Set up on the server box:

```bash
sudo elite-members protect        # finds the running AssettoServers, asks which ones, writes their settings
```

Then restart those servers. It adds the in-game window to `csp_extra_options.ini` and connects AssettoServer's plugin port to this service in `server_cfg.ini` and `extra_cfg.yml` (backups: `.before-members`). No plugin file needed. Tested with AssettoServer 0.0.54 and 0.0.55-pre50. `sudo elite-members unprotect` takes it out again.

```bash
sudo elite-members cars                                          # what is locked
sudo elite-members car sayrx_mustang_darkhorse_blackedout elite  # free, basic or elite; counts at once
sudo elite-members online                                        # who sits in a paid car, and whether he may
```

What happens in a paid car, decided on the server box and not in the player's game:

- He has the tier: nothing, he drives.
- He doesn't: the car is parked, a window offers the login, and after 3 minutes he is kicked so the car is free again. If the car drives anyway, he is out within seconds.
- The membership is looked up again every 10 minutes. If it ended, he is told and kicked 30 seconds later.
- A login is needed once per player, ever. After that he is known by his Steam ID, on every server of this machine and on any PC.
- Discord or Patreon down: everybody keeps the last known tier for up to 3 days.

In `test` mode this counts for testers only. Before going `live`, make sure `extra_cfg.yml` says `UseSteamAuth: true` (0.0.54 and older have it off by default, the newest ones on): then nobody can join under a subscriber's Steam ID.

## Install on the Ubuntu server

```bash
curl -fsSL https://raw.githubusercontent.com/mkelitex/elitehub/main/members/install.sh | sudo bash
```

It asks for your driver name, starts the service on port **8096**, and runs the self test. After it, lock the cars with `sudo elite-members protect` (see above). Run the same command again to update.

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

- A login stays valid. The tier is looked up again every 10 minutes while the player is on, so an ended subscription is noticed by itself.
- If Discord or Patreon is down, everybody keeps their tier for up to 3 days.
- One Discord or Patreon account counts for one player at a time.
- **Before going live:** put the service behind a domain with HTTPS and set it with `sudo elite-members url https://...`. On plain `http://` the login token travels unencrypted.
- Someone who changes their own game files can fake an unlock on their own PC. Things that must stay paid (files, server actions) have to be handed out by a server that checks the tier.

Remove it: `sudo systemctl disable --now elite-members && sudo rm -r /opt/elite-members /usr/local/bin/elite-members /etc/systemd/system/elite-members.service`
