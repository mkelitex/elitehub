# Street race cash

Money, wins and best win streaks of the 1v1 street races (`elite_streetrace`). It has its own service, port and database and has nothing to do with the HUD's leaderboard. It is game money only.

## Install on the Ubuntu server

```bash
cd ~/elitehub/streetcash        # wherever this folder is on the server
sudo bash install.sh
```

It runs as the service `street-cash` on port **8097**, starts by itself on boot, and opens the port in `ufw` if ufw is on. If your host has its own cloud firewall, open 8097 there too. Races count only for players connected to the game server `http://154.53.44.125:8102`. For other or more servers, install with the full list: `sudo VERIFY=http://IP:HTTP_PORT,http://IP:HTTP_PORT bash install.sh`. (The HUD leaderboard has its own list.)

Then add this to the street race script's section in `csp_extra_options.ini` and restart AssettoServer:

```ini
STREETRACE_CASH_URL = 'http://154.53.44.125:8097'
```

## Rules

- Every new player starts with $400.
- In the race window each player sets the range he races for: $100 to $20,000, normally $100 to $400. The stake is the most both agree to and both have. If the ranges don't meet, or somebody switched cash off, it is a race without cash.
- The winner gets the loser's stake. Both games have to report the same result. If they contradict each other, no money moves. If the opponent left, the one report counts after 25 s.
- Going to the pits before GO cancels the race. After GO the stake goes to the other driver.
- Somebody with less than $100 can't race for cash; winning a race without cash pays him $100, at most every 10 minutes.
- Wins and streaks count in every 1v1 race. The board (key B) is sorted by money.

## Manage

```bash
sudo street-cash top                     # the board
sudo street-cash find mkelite            # one player (name or Steam ID)
sudo street-cash races                   # the last 30 races and what was paid
sudo street-cash money "Player" 5000     # set somebody's money
sudo street-cash remove "Player"         # delete a player, he starts over with $400
sudo street-cash reset                   # wipe everything
sudo street-cash check                   # which game servers it reaches, and who is on them
```
