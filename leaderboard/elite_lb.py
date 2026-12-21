#!/usr/bin/env python3
"""
MkElite StreetLegends leaderboard: best 1/4 mile and best drift chain, per car.

One file, Python 3.8+ standard library only (no pip installs). Data lives in a single
SQLite file. Run it on the same Ubuntu box as AssettoServer.

  Run the service:
    python3 elite_lb.py serve --port 8095 --verify http://154.53.44.125:8083,http://154.53.44.125:8090

  Manage records (works while the service is running):
    python3 elite_lb.py cars                    cars that have records
    python3 elite_lb.py top drag ks_nissan_gtr  top 20 for a car, with record ids
    python3 elite_lb.py find mkelite            every record of a player (name or Steam ID)
    python3 elite_lb.py remove 12 15            delete records by id
    python3 elite_lb.py reset drift             wipe a whole board (drag, drift, tandem or all)
    python3 elite_lb.py reset drag --car ks_nissan_gtr   wipe one car on one board
    python3 elite_lb.py ban "Some Cheater" --reason "fake times"   delete their records + block them
    python3 elite_lb.py unban "Some Cheater"
    python3 elite_lb.py bans

  The database file defaults to leaderboard.db next to this script; --db or ELITE_LB_DB changes it.
"""

import argparse
import json
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

VERSION = 1
DEFAULT_VERIFY = 'http://154.53.44.125:8083,http://154.53.44.125:8090,http://154.53.44.125:8088,http://154.53.44.125:8089,http://154.53.44.125:8087,http://154.53.44.125:8099,http://154.53.44.125:8085,http://144.126.154.106:8095'
SERVICE_FILE = '/etc/systemd/system/elite-lb.service'
BOARDS = ('drag', 'drift', 'tandem', 'cutup')
LOWER_IS_BETTER = {'drag': True, 'drift': False, 'tandem': False, 'cutup': False}

# sanity limits: anything outside these is rejected as impossible
DRAG_MIN_S, DRAG_MAX_S = 4.0, 60.0        # 1/4 mile time
# NHRA server: cars run 3.x s, so times down to NHRA_DRAG_MIN_S are accepted from these servers only
NHRA_SERVERS = ('154.53.44.125:8089',)
# servers with their own separate leaderboard (their cars aren't comparable with the other servers):
# records set there are kept apart under '<car>@<pool>' and never mix with the other servers' records
POOL_SERVERS = {'154.53.44.125:8085': 'arcade'}
NHRA_DRAG_MIN_S = 3.0
TRAP_MAX_KMH = 600.0
DRIFT_MAX_PTS_PER_S = 80000.0             # HUD formula tops out at 400 km/h x full angle x2 x99 combo
DRIFT_MAX_CLIP_BONUS = 250000.0           # clip bonuses on top (2,500 each, 100 clips)
TANDEM_MAX_CARS = 8                       # tandem multiplies points by the number of cars (up to this)
DRIFT_MAX_CHAIN_S = 900.0
CUTUP_MAX_PTS_PER_S = 600000.0            # cut up: near misses (999 x99 combo) several a second + oncoming
CUTUP_MAX_RUN_S = 7200.0
SUBMIT_GAP_S = 1.0                        # per player and board, between submissions (a drift bank takes 1.5 s)
VERIFY_CACHE_S = 5.0                      # how long a fetched AssettoServer player list is reused

CAR_RE = re.compile(r'^[A-Za-z0-9_.\-]{1,64}$')


def default_db():
    return os.environ.get('ELITE_LB_DB') or os.path.join(os.path.dirname(os.path.abspath(__file__)), 'leaderboard.db')


def connect(path):
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA journal_mode=WAL')
    db.execute('PRAGMA busy_timeout=10000')
    db.executescript('''
      CREATE TABLE IF NOT EXISTS records (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        board       TEXT NOT NULL,
        car         TEXT NOT NULL,
        car_name    TEXT NOT NULL DEFAULT '',
        player_id   TEXT NOT NULL,
        player_name TEXT NOT NULL,
        value       REAL NOT NULL,
        extra       REAL,
        track       TEXT NOT NULL DEFAULT '',
        created     INTEGER NOT NULL,
        UNIQUE (board, car, player_id)
      );
      CREATE INDEX IF NOT EXISTS records_board_car ON records (board, car, value);
      CREATE TABLE IF NOT EXISTS bans (
        key     TEXT PRIMARY KEY,
        name    TEXT NOT NULL DEFAULT '',
        reason  TEXT NOT NULL DEFAULT '',
        created INTEGER NOT NULL
      );
    ''')
    # which server a record came from (added later: older records have '')
    if 'server' not in [r[1] for r in db.execute('PRAGMA table_info(records)')]:
        db.execute("ALTER TABLE records ADD COLUMN server TEXT NOT NULL DEFAULT ''")
        db.commit()
    db.execute('CREATE INDEX IF NOT EXISTS records_board_server ON records (board, server, value)')
    return db


def clean_name(s, limit=32):
    s = ''.join(ch for ch in str(s or '') if ch.isprintable()).strip()
    return s[:limit]


def order_sql(board):
    return 'ASC' if LOWER_IS_BETTER[board] else 'DESC'


def better(board, a, b):
    """True if value a beats value b on this board."""
    return a < b if LOWER_IS_BETTER[board] else a > b


def rank_of(db, board, car, value):
    op = '<' if LOWER_IS_BETTER[board] else '>'
    n = db.execute(f'SELECT COUNT(*) FROM records WHERE board=? AND car=? AND value {op} ?', (board, car, value)).fetchone()[0]
    return n + 1


def is_banned(db, player_id, player_name):
    keys = (player_id.lower(), player_name.lower())
    return db.execute('SELECT 1 FROM bans WHERE key IN (?, ?)', keys).fetchone() is not None


# ---------------------------------------------------------------------------
# Checking that the submitter is really on one of the AssettoServer servers
# ---------------------------------------------------------------------------
class Verifier:
    def __init__(self, urls):
        self.urls = [u.rstrip('/') for u in urls if u]
        self.cache = {}            # url -> (time, set of (name_lower, model))
        self.lock = threading.Lock()

    def players(self, url):
        with self.lock:
            hit = self.cache.get(url)
            if hit and time.time() - hit[0] < VERIFY_CACHE_S:
                return hit[1]
        found = set()
        try:
            with urllib.request.urlopen(url + '/api/details', timeout=3) as r:
                data = json.loads(r.read().decode('utf-8', 'replace'))
            for c in (data.get('players') or {}).get('Cars') or []:
                if c.get('IsConnected') and c.get('DriverName'):
                    found.add((str(c['DriverName']).strip().lower(), str(c.get('Model') or '').lower()))
        except Exception as e:  # server down / wrong port: nobody verified from it
            log(f'verify: could not read {url}/api/details: {e}')
        with self.lock:
            self.cache[url] = (time.time(), found)
        return found

    def find(self, name, car=None):
        """The server this player is connected to (with this car, if given), '' if verification is off,
        None if they're on none of them."""
        if not self.urls:
            return ''
        n = name.strip().lower()
        c = car.lower() if car is not None else None   # CSP gives the car id in lower case, the server as in its folder name
        for u in self.urls:
            for pn, model in self.players(u):
                if pn == n and (c is None or model == c):
                    return u
        return None

    def check(self, name, car):
        return self.find(name, car) is not None


def log(msg):
    print(time.strftime('%Y-%m-%d %H:%M:%S'), msg, flush=True)


# ---------------------------------------------------------------------------
# HTTP service
# ---------------------------------------------------------------------------
class Service:
    def __init__(self, db_path, verifier):
        self.db_path = db_path
        self.verifier = verifier
        self.last_submit = {}
        self.lock = threading.Lock()
        connect(db_path).close()

    def submit(self, d):
        board = d.get('board')
        if board not in BOARDS:
            return 400, {'ok': False, 'error': 'bad board'}
        car = str(d.get('car') or '')
        if not CAR_RE.match(car):
            return 400, {'ok': False, 'error': 'bad car'}
        name = clean_name(d.get('name'))
        pid = clean_name(d.get('playerId') or name, 64)
        if not name or not pid:
            return 400, {'ok': False, 'error': 'missing name'}
        try:
            value = float(d.get('value'))
            extra = float(d['extra']) if d.get('extra') is not None else None
        except (TypeError, ValueError):
            return 400, {'ok': False, 'error': 'bad value'}

        if board == 'drag':
            if not (NHRA_DRAG_MIN_S <= value <= DRAG_MAX_S) or (extra is not None and not (0 < extra <= TRAP_MAX_KMH)):
                return 422, {'ok': False, 'error': 'impossible time'}
        elif board == 'cutup':
            try:
                dur = float(d.get('duration'))
            except (TypeError, ValueError):
                return 422, {'ok': False, 'error': 'missing duration'}
            if not (0 < dur <= CUTUP_MAX_RUN_S) or not (0 < value <= dur * CUTUP_MAX_PTS_PER_S):
                return 422, {'ok': False, 'error': 'impossible score'}
            value = float(int(value + 0.5))
        else:
            try:
                dur = float(d.get('duration'))
            except (TypeError, ValueError):
                return 422, {'ok': False, 'error': 'missing duration'}
            cars = TANDEM_MAX_CARS if board == 'tandem' else 1
            if not (0 < dur <= DRIFT_MAX_CHAIN_S) or not (0 < value <= (dur * DRIFT_MAX_PTS_PER_S + DRIFT_MAX_CLIP_BONUS) * cars):
                return 422, {'ok': False, 'error': 'impossible score'}
            value = float(int(value + 0.5))

        with self.lock:
            now = time.time()
            key = (pid, board)
            if now - self.last_submit.get(key, 0) < SUBMIT_GAP_S:
                return 429, {'ok': False, 'error': 'too fast'}
            self.last_submit[key] = now

        server = self.verifier.find(name, car)
        if server is None:
            return 403, {'ok': False, 'error': 'not connected to the server with this car'}
        plain_car, car = car, pool_car(car, server)  # a server with its own board keeps its records apart
        # under 4 s only counts from the NHRA server
        if board == 'drag' and value < DRAG_MIN_S and not is_nhra(server):
            return 422, {'ok': False, 'error': 'impossible time'}

        db = connect(self.db_path)
        try:
            if is_banned(db, pid, name):
                return 403, {'ok': False, 'error': 'banned'}
            row = db.execute('SELECT id, value FROM records WHERE board=? AND car=? AND player_id=?', (board, car, pid)).fetchone()
            improved = row is None or better(board, value, row['value'])
            car_name = clean_name(d.get('carName') or plain_car, 64)
            track = clean_name(d.get('track'), 64)
            if row is None:
                db.execute('INSERT INTO records (board, car, car_name, player_id, player_name, value, extra, track, created, server) '
                           'VALUES (?,?,?,?,?,?,?,?,?,?)', (board, car, car_name, pid, name, value, extra, track, int(time.time()), server))
            elif improved:
                db.execute('UPDATE records SET value=?, extra=?, player_name=?, car_name=?, track=?, created=?, server=? WHERE id=?',
                           (value, extra, name, car_name, track, int(time.time()), server, row['id']))
            else:
                db.execute('UPDATE records SET player_name=? WHERE id=?', (name, row['id']))
            db.commit()
            best = value if improved else row['value']
            rank = rank_of(db, board, car, best)
            total = db.execute('SELECT COUNT(*) FROM records WHERE board=? AND car=?', (board, car)).fetchone()[0]
            if improved:
                log(f'{board} {car} {name}: {value:g} (rank {rank}/{total})')
            return 200, {'ok': True, 'improved': improved, 'best': best, 'rank': rank, 'total': total}
        finally:
            db.close()

    def top(self, q):
        if (q.get('scope') or [''])[0] == 'server':
            return self.top_server(q)
        board = (q.get('board') or [''])[0]
        car = (q.get('car') or [''])[0]
        if board not in BOARDS or not CAR_RE.match(car):
            return 400, {'ok': False, 'error': 'bad board or car'}
        try:
            limit = max(1, min(50, int((q.get('limit') or ['10'])[0])))
        except ValueError:
            limit = 10
        pid = clean_name((q.get('player') or [''])[0], 64)
        name = clean_name((q.get('name') or [''])[0])
        shown = car
        if name and POOL_SERVERS:                    # on a server with its own board: that pool's records
            car = pool_car(car, self.verifier.find(name))
        db = connect(self.db_path)
        try:
            rows = db.execute(f'SELECT player_id, player_name, value, extra, created, car_name FROM records '
                              f'WHERE board=? AND car=? ORDER BY value {order_sql(board)}, created ASC LIMIT ?',
                              (board, car, limit)).fetchall()
            out, rank, prev = [], 0, None
            for i, r in enumerate(rows):
                if r['value'] != prev:
                    rank, prev = i + 1, r['value']
                out.append({'rank': rank, 'name': r['player_name'], 'value': r['value'], 'extra': r['extra'],
                            'date': r['created'], 'you': bool(pid) and r['player_id'] == pid})
            you = None
            if pid:
                mine = db.execute('SELECT value, extra FROM records WHERE board=? AND car=? AND player_id=?', (board, car, pid)).fetchone()
                if mine:
                    you = {'rank': rank_of(db, board, car, mine['value']), 'value': mine['value'], 'extra': mine['extra']}
            total = db.execute('SELECT COUNT(*) FROM records WHERE board=? AND car=?', (board, car)).fetchone()[0]
            car_name = rows[0]['car_name'] if rows else shown
            return 200, {'ok': True, 'board': board, 'car': shown, 'carName': car_name, 'rows': out, 'you': you, 'total': total}
        finally:
            db.close()


    def top_server(self, q):
        """Best records of every car on the server the asking player is on (name= finds the server)."""
        board = (q.get('board') or [''])[0]
        if board not in BOARDS:
            return 400, {'ok': False, 'error': 'bad board or car'}
        try:
            limit = max(1, min(50, int((q.get('limit') or ['10'])[0])))
        except ValueError:
            limit = 10
        pid = clean_name((q.get('player') or [''])[0], 64)
        name = clean_name((q.get('name') or [''])[0])
        server = self.verifier.find(name) if name else None
        if server is None and self.verifier.urls:
            return 200, {'ok': True, 'board': board, 'scope': 'server', 'rows': [], 'you': None, 'total': 0,
                         'note': 'not on a known server'}
        db = connect(self.db_path)
        try:
            where, args = 'board=?', [board]
            if server:                              # '' = verification off: the whole board
                saved = [r[0] for r in db.execute('SELECT DISTINCT server FROM records WHERE board=?', (board,))]
                servers = [v for v in saved if same_server(v, server)] or [server]
                where = 'board=? AND server IN (%s)' % ','.join('?' * len(servers))
                args = [board] + servers
            rows = db.execute(f'SELECT player_id, player_name, value, extra, created, car_name, car FROM records '
                              f'WHERE {where} ORDER BY value {order_sql(board)}, created ASC LIMIT ?', args + [limit]).fetchall()
            out, rank, prev = [], 0, None
            for i, r in enumerate(rows):
                if r['value'] != prev:
                    rank, prev = i + 1, r['value']
                out.append({'rank': rank, 'name': r['player_name'], 'value': r['value'], 'extra': r['extra'],
                            'date': r['created'], 'carName': r['car_name'] or r['car'],
                            'you': bool(pid) and r['player_id'] == pid})
            you = None
            if pid:
                mine = db.execute(f'SELECT value, extra, car_name FROM records WHERE {where} AND player_id=? '
                                  f'ORDER BY value {order_sql(board)} LIMIT 1', args + [pid]).fetchone()
                if mine:
                    op = '<' if LOWER_IS_BETTER[board] else '>'
                    better_n = db.execute(f'SELECT COUNT(*) FROM records WHERE {where} AND value {op} ?', args + [mine['value']]).fetchone()[0]
                    you = {'rank': better_n + 1, 'value': mine['value'], 'extra': mine['extra'], 'carName': mine['car_name']}
            total = db.execute(f'SELECT COUNT(*) FROM records WHERE {where}', args).fetchone()[0]
            return 200, {'ok': True, 'board': board, 'scope': 'server', 'rows': out, 'you': you, 'total': total}
        finally:
            db.close()


LOOPBACK = ('127.0.0.1', 'localhost', '::1', '')


def host_port(url):
    u = urlparse(url if '://' in url else 'http://' + url)
    return (u.hostname or '').lower(), u.port


def same_server(stored, current):
    """Is a record's server (as saved) the server the player is on now? A record saved before servers were
    recorded ('') counts for every server; a server saved under a local address (127.0.0.1:8083, the old
    default list) is the same server as its public address with that port (154.53.44.125:8083)."""
    if not stored or stored == current:
        return True
    sh, sp = host_port(stored)
    ch, cp = host_port(current)
    if sp is None or sp != cp:
        return False
    return sh == ch or sh in LOOPBACK


def pool_of(server):
    """The separate pool this server's records go to ('' = the shared one)."""
    if not server:
        return ''
    for addr, pool in POOL_SERVERS.items():
        if same_server(server, 'http://' + addr):
            return pool
    return ''


def pool_car(car, server):
    pool = pool_of(server)
    return car + '@' + pool if pool else car


def is_nhra(server):
    """Is this the NHRA server (or its local 127.0.0.1 address with the same port)?"""
    if not server:
        return False
    return any(same_server(server, 'http://' + n) for n in NHRA_SERVERS)


def make_handler(service):
    class Handler(BaseHTTPRequestHandler):
        server_version = 'EliteLB/%d' % VERSION

        def reply(self, code, obj):
            body = json.dumps(obj).encode('utf-8')
            self.send_response(code)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            u = urlparse(self.path)
            if u.path == '/top':
                self.reply(*service.top(parse_qs(u.query)))
            elif u.path == '/health':
                self.reply(200, {'ok': True, 'version': VERSION})
            else:
                self.reply(404, {'ok': False, 'error': 'not found'})

        def do_POST(self):
            if urlparse(self.path).path != '/submit':
                return self.reply(404, {'ok': False, 'error': 'not found'})
            try:
                n = int(self.headers.get('Content-Length') or 0)
                if n <= 0 or n > 4096:
                    return self.reply(400, {'ok': False, 'error': 'bad size'})
                data = json.loads(self.rfile.read(n).decode('utf-8'))
                if not isinstance(data, dict):
                    raise ValueError
            except (ValueError, UnicodeDecodeError):
                return self.reply(400, {'ok': False, 'error': 'bad json'})
            try:
                self.reply(*service.submit(data))
            except Exception as e:
                log(f'submit error: {e}')
                self.reply(500, {'ok': False, 'error': 'server error'})

        def log_message(self, fmt, *args):
            pass   # quiet: only submissions that improve a record are logged

    return Handler


def serve(args):
    verifier = Verifier((args.verify or '').split(','))
    service = Service(args.db, verifier)
    httpd = ThreadingHTTPServer((args.host, args.port), make_handler(service))
    log(f'leaderboard on {args.host}:{args.port}, db {args.db}, '
        f'verify {", ".join(verifier.urls) if verifier.urls else "OFF (anyone can submit)"}')
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


# ---------------------------------------------------------------------------
# Admin commands
# ---------------------------------------------------------------------------
def fmt_value(board, v, extra=None):
    if board == 'drag':
        return f'{v:.3f}s' + (f'  {extra / 1.609344:.0f} mph' if extra else '')
    return f'{int(v):,} pts'


def when(ts):
    return time.strftime('%Y-%m-%d %H:%M', time.localtime(ts))


def cmd_cars(db, args):
    boards = [args.board] if args.board else BOARDS
    for b in boards:
        rows = db.execute(f'SELECT car, car_name, COUNT(*) n, {"MIN" if LOWER_IS_BETTER[b] else "MAX"}(value) best '
                          f'FROM records WHERE board=? GROUP BY car ORDER BY car', (b,)).fetchall()
        print(f'== {b} ({len(rows)} cars)')
        for r in rows:
            print(f'  {r["car"]:<40} {r["n"]:>4} records   best {fmt_value(b, r["best"])}')


def cmd_top(db, args):
    rows = db.execute(f'SELECT * FROM records WHERE board=? AND car=? ORDER BY value {order_sql(args.board)}, created ASC LIMIT ?',
                      (args.board, args.car, args.limit)).fetchall()
    if not rows:
        print('no records')
    for i, r in enumerate(rows, 1):
        print(f'  #{i:<3} id {r["id"]:<6} {r["player_name"]:<24} {fmt_value(args.board, r["value"], r["extra"]):<22} '
              f'{when(r["created"])}  {r["player_id"]}')


def cmd_find(db, args):
    k = args.player.lower()
    rows = db.execute('SELECT * FROM records WHERE lower(player_name) LIKE ? OR lower(player_id)=? ORDER BY board, car',
                      (f'%{k}%', k)).fetchall()
    if not rows:
        print('no records')
    for r in rows:
        print(f'  id {r["id"]:<6} {r["board"]:<6} {r["car"]:<36} {r["player_name"]:<24} '
              f'{fmt_value(r["board"], r["value"], r["extra"]):<22} {when(r["created"])}  {r["player_id"]}')


def cmd_remove(db, args):
    for rid in args.ids:
        r = db.execute('SELECT * FROM records WHERE id=?', (rid,)).fetchone()
        if not r:
            print(f'  id {rid}: not found')
            continue
        db.execute('DELETE FROM records WHERE id=?', (rid,))
        print(f'  removed id {rid}: {r["board"]} {r["car"]} {r["player_name"]} {fmt_value(r["board"], r["value"], r["extra"])}')
    db.commit()


def confirm(args, what):
    if args.yes:
        return True
    ans = input(f'Delete {what}? Type yes to confirm: ')
    return ans.strip().lower() == 'yes'


def cmd_reset(db, args):
    boards = BOARDS if args.board == 'all' else (args.board,)
    where, params = 'board IN (%s)' % ','.join('?' * len(boards)), list(boards)
    if args.car:
        where += ' AND car=?'
        params.append(args.car)
    n = db.execute(f'SELECT COUNT(*) FROM records WHERE {where}', params).fetchone()[0]
    what = f'{n} {"/".join(boards)} records' + (f' for {args.car}' if args.car else '')
    if n == 0:
        print('nothing to delete')
        return
    if not confirm(args, what):
        print('cancelled')
        return
    db.execute(f'DELETE FROM records WHERE {where}', params)
    db.commit()
    print(f'deleted {what}')


def cmd_ban(db, args):
    k = args.player.strip()
    rows = db.execute('SELECT DISTINCT player_id, player_name FROM records WHERE lower(player_name)=? OR lower(player_id)=?',
                      (k.lower(), k.lower())).fetchall()
    keys = {k.lower()} | {r['player_id'].lower() for r in rows} | {r['player_name'].lower() for r in rows}
    for key in keys:
        db.execute('INSERT OR REPLACE INTO bans (key, name, reason, created) VALUES (?,?,?,?)',
                   (key, k, args.reason or '', int(time.time())))
    n = 0
    for r in rows:
        n += db.execute('DELETE FROM records WHERE player_id=?', (r['player_id'],)).rowcount
    db.commit()
    print(f'banned {k} ({len(keys)} name/id keys), removed {n} records')


def cmd_unban(db, args):
    k = args.player.strip().lower()
    n = db.execute('DELETE FROM bans WHERE key=? OR lower(name)=?', (k, k)).rowcount
    db.commit()
    print(f'removed {n} ban keys' if n else 'not banned')


def cmd_bans(db, args):
    rows = db.execute('SELECT * FROM bans ORDER BY created').fetchall()
    if not rows:
        print('no bans')
    for r in rows:
        print(f'  {r["key"]:<32} {when(r["created"])}  {r["reason"]}')


def service_verify_list():
    """The --verify list the installed service runs with (from its systemd file), else the default."""
    try:
        with open(SERVICE_FILE) as f:
            m = re.search(r'--verify\s+(\S+)', f.read())
        if m:
            return m.group(1).strip('"\''), SERVICE_FILE
    except OSError:
        pass
    return DEFAULT_VERIFY, 'default list'


def cmd_check(args):
    urls, src = (args.verify, 'given') if args.verify is not None else service_verify_list()
    urls = [u.rstrip('/') for u in urls.split(',') if u]
    print(f'Servers ({src}):')
    if not urls:
        print('  none: verification is off, anyone can submit')
        return 0
    bad = 0
    for u in urls:
        try:
            with urllib.request.urlopen(u + '/api/details', timeout=4) as r:
                data = json.loads(r.read().decode('utf-8', 'replace'))
        except Exception as e:
            bad += 1
            print(f'  {u:<34} NOT REACHABLE ({e}) -> players on it can\'t save results')
            continue
        cars = [c for c in ((data.get('players') or {}).get('Cars') or []) if c.get('IsConnected') and c.get('DriverName')]
        print(f'  {u:<34} ok, {len(cars)} player(s) connected')
        for c in cars:
            print(f'      {c["DriverName"]}  ({c.get("Model") or "?"})')
    return 1 if bad else 0


def main(argv=None):
    p = argparse.ArgumentParser(description='MkElite leaderboard (drag + drift, per car)')
    p.add_argument('--db', default=default_db(), help='SQLite file (default: leaderboard.db next to this script)')
    sub = p.add_subparsers(dest='cmd', required=True)

    s = sub.add_parser('serve', help='run the leaderboard service')
    s.add_argument('--host', default='0.0.0.0')
    s.add_argument('--port', type=int, default=8095)
    s.add_argument('--verify', default=DEFAULT_VERIFY,
                   help='AssettoServer HTTP address(es), comma separated; only connected players can submit. "" = off')

    s = sub.add_parser('cars', help='cars that have records')
    s.add_argument('board', nargs='?', choices=BOARDS)
    s = sub.add_parser('top', help='top records for a car')
    s.add_argument('board', choices=BOARDS)
    s.add_argument('car')
    s.add_argument('--limit', type=int, default=20)
    s = sub.add_parser('find', help="a player's records (name part or Steam ID)")
    s.add_argument('player')
    s = sub.add_parser('remove', help='delete records by id')
    s.add_argument('ids', type=int, nargs='+')
    s = sub.add_parser('reset', help='wipe a board (optionally one car)')
    s.add_argument('board', choices=BOARDS + ('all',))
    s.add_argument('--car')
    s.add_argument('--yes', action='store_true', help='skip the confirmation')
    s = sub.add_parser('ban', help='delete a player\'s records and block new ones')
    s.add_argument('player')
    s.add_argument('--reason', default='')
    s = sub.add_parser('unban')
    s.add_argument('player')
    sub.add_parser('bans')
    s = sub.add_parser('check', help='which servers the leaderboard can reach, and who it sees on them')
    s.add_argument('--verify', help='servers to check (default: the running service\'s list)')

    args = p.parse_args(argv)
    if args.cmd == 'serve':
        return serve(args)
    if args.cmd == 'check':
        return cmd_check(args)
    db = connect(args.db)
    try:
        {'cars': cmd_cars, 'top': cmd_top, 'find': cmd_find, 'remove': cmd_remove, 'reset': cmd_reset,
         'ban': cmd_ban, 'unban': cmd_unban, 'bans': cmd_bans}[args.cmd](db, args)
    finally:
        db.close()


if __name__ == '__main__':
    sys.exit(main())
