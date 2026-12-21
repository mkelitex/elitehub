# MkElite leaderboard

Best 1/4 mile time, best drift chain, best tandem drift chain and best cut up run, per car, for the `elite_hud`, `elite_hud_drift` and `elite_hud_cutup` scripts.
It is one Python file (standard library only) plus one SQLite database file, so there is nothing to install with pip.

## Install on the Ubuntu server

```bash
cd ~/elitehub/leaderboard            # wherever this folder is on the server
sudo bash install.sh
```

By default the leaderboard listens on port **8095**. A result is accepted only from players connected to one of these servers (address and `HTTP_PORT` from each `server_cfg.ini`):

| Server | Address |
|---|---|
| Drift | http://154.53.44.125:8083 |
| Drag | http://154.53.44.125:8090 |
| Drag 2 | http://154.53.44.125:8088 |
| Drag 3 | http://154.53.44.125:8089 |
| Server on port 8087 | http://154.53.44.125:8087 |
| Server on port 8099 | http://154.53.44.125:8099 |
| Server on port 8085 | http://154.53.44.125:8085 |
| Server on 144.126.154.106 | http://144.126.154.106:8095 |

If you add a server or change a port, run the install again with the full list:

```bash
sudo VERIFY=http://154.53.44.125:8083,http://154.53.44.125:8090,http://154.53.44.125:8088,http://154.53.44.125:8089,http://154.53.44.125:8087,http://154.53.44.125:8099,http://154.53.44.125:8085,http://144.126.154.106:8095,http://IP:NEWPORT bash install.sh
```

The leaderboard's own port can't be a server's `HTTP_PORT` on the same machine (the install script stops if it is). Servers on other machines can use any port.

The install script does the following:

- Runs the leaderboard as a service called `elite-lb`, which starts on boot and restarts if it stops.
- Stores the database at `/opt/elite-lb/leaderboard.db`. Back it up by copying that file.
- Opens the port in `ufw`, if ufw is on. If your host also has a cloud firewall, open the port there too.

## Point the HUD at it

Add the following line to each server's `csp_extra_options.ini`, in the same section as `SCRIPT=`, then restart AssettoServer:

```ini
LEADERBOARD_URL = 'http://YOUR.PUBLIC.IP:8095'
```

Keep the quotes.

In game, **L** opens the board for the car you're driving.
Each press of L shows the next list, then closes:

| Server | 1st L | 2nd L | 3rd L |
|---|---|---|---|
| Drag | Best 1/4 mile in your car | Best 1/4 mile on this server, all cars (player, time, car) | Closed |
| Drift | Best drift and tandem in your car | Best drift and tandem on this server, all cars | Closed |
| Cut up | Best cut up runs on this server, all cars (player, score, car) | Best 1/4 mile on this server, all cars | Closed |

On a drag server with drift mode switched on, the drift lists come after the drag ones.
"This server" is the server you're on: each result records which server (from `VERIFY`) it came from.
Results saved before this was added have no server, so they only appear in the per-car lists until that player sets a new best.

## Manage records

```bash
sudo elite-lb cars                          # cars that have records
sudo elite-lb top drag ks_nissan_gtr        # top 20 with record ids
sudo elite-lb find mkelite                  # all records of a player (name or Steam ID)
sudo elite-lb remove 12 15                  # delete records by id
sudo elite-lb reset drift                   # wipe the drift board (asks to type yes)
sudo elite-lb reset tandem                  # wipe the tandem drift board
sudo elite-lb top tandem ks_nissan_gtr      # top tandem drift chains for a car
sudo elite-lb reset cutup                   # wipe the cut up board
sudo elite-lb check                         # which servers the leaderboard can reach, and who it sees on them
sudo elite-lb reset drag --car ks_nissan_gtr  # wipe one car on one board
sudo elite-lb reset all                     # wipe everything
sudo elite-lb ban "Some Cheater" --reason "fake times"   # removes their records, blocks new ones
sudo elite-lb unban "Some Cheater"
sudo elite-lb bans
```

These commands work while the service is running, and the boards in game update within 30 seconds.

Service commands: `sudo systemctl status elite-lb`, `sudo systemctl restart elite-lb`, `journalctl -u elite-lb -f`. The log lists every new best.

## What it checks

- **Players:** a result is only accepted when that driver name is connected to one of your AssettoServer servers, in that car.
- **Impossible results:** 1/4 mile times under 4 s, trap speeds over 600 km/h, and drift or cut up scores higher than the HUD can produce in that time are rejected.
- **Bests only:** each player keeps one best per car per board. Submissions are limited to one per second per board.
- **Limit:** someone who edits their own copy of the script can still send a fake result while they're connected. That is what `remove` and `ban` are for.
