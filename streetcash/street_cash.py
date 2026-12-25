#!/usr/bin/env python3
"""
MkElite street race cash: money, wins and win streaks of the 1v1 street races (elite_streetrace).

Independent of the HUD's leaderboard (own file, own port, own database). Python 3.8+ standard library only.
It is game money: it can't be bought, paid out or moved to anybody other than by racing.

  Run the service:   python3 street_cash.py serve --port 8096 --verify http://IP:HTTP_PORT,http://IP:HTTP_PORT
  Manage it (works while the service is running):
    python3 street_cash.py top                    the board
    python3 street_cash.py find mkelite           a player (name or Steam ID)
    python3 street_cash.py races                  the last 30 races and what was paid
    python3 street_cash.py money "Player" 5000    set somebody's money
    python3 street_cash.py remove "Player"        delete a player (starts over with $400)
    python3 street_cash.py reset                  wipe everything
    python3 street_cash.py check                  which game servers it can reach, and who is on them

  How a race is settled: both drivers' games say who they race and what they are willing to race for. The stake is the
  highest amount both agree to and both have. Afterwards both games report who won: the same answer from both moves the
  money, two different answers move nothing. If only one reports (the other left), that report counts after 25 s.
"""
import argparse, json, os, re, sqlite3, sys, threading, time, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

START_MONEY = 400
STAKE_MIN, STAKE_MAX, STAKE_DEFAULT = 100, 20000, 400
BROKE_PRIZE, BROKE_EVERY_S = 100, 600     # below STAKE_MIN: winning a race without cash pays this, at most this often
JOIN_S = 20                               # both drivers have to sign up within this time
ALONE_S = 25                              # one report without the other counts after this time
FORGET_S = 300                            # a race nobody reported is dropped
MIN_RACE_S = 2.5                          # nothing is won faster than this after signing up
VERIFY_CACHE_S = 5.0
SERVICE_FILE = '/etc/systemd/system/street-cash.service'
DEFAULT_VERIFY = ','.join(['http://154.53.44.125:%d' % p for p in (8083, 8090, 8088, 8089, 8087, 8099, 8085)] + ['http://144.126.154.106:8095'])


def log(msg):
    print(time.strftime('%Y-%m-%d %H:%M:%S'), msg, flush=True)


def default_db():
    return os.environ.get('STREET_CASH_DB') or os.path.join(os.path.dirname(os.path.abspath(__file__)), 'streetcash.db')


def connect(path):
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA journal_mode=WAL')
    db.executescript('''
      CREATE TABLE IF NOT EXISTS players (
        pid TEXT PRIMARY KEY, name TEXT NOT NULL, money INTEGER NOT NULL, wins INTEGER NOT NULL DEFAULT 0,
        races INTEGER NOT NULL DEFAULT 0, streak INTEGER NOT NULL DEFAULT 0, best INTEGER NOT NULL DEFAULT 0,
        prize_at INTEGER NOT NULL DEFAULT 0, created INTEGER NOT NULL, seen INTEGER NOT NULL);
      CREATE TABLE IF NOT EXISTS races (
        id INTEGER PRIMARY KEY AUTOINCREMENT, at INTEGER NOT NULL, winner TEXT NOT NULL, loser TEXT NOT NULL,
        stake INTEGER NOT NULL, note TEXT NOT NULL DEFAULT '');
      CREATE INDEX IF NOT EXISTS players_money ON players (money DESC);
    ''')
    return db


def clean(s, limit=32):
    return ''.join(ch for ch in str(s or '') if ch.isprintable()).strip()[:limit]


class Verifier:
    """Who is on the game servers right now, from AssettoServer's own list."""
    def __init__(self, urls):
        self.urls, self.cache, self.lock = [u.rstrip('/') for u in urls if u], {}, threading.Lock()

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
                    found.add(clean(c['DriverName']).lower())
        except Exception as e:
            log(f'verify: could not read {url}/api/details: {e}')
        with self.lock:
            self.cache[url] = (time.time(), found)
        return found

    def together(self, name, opp=None):
        """Is this player on one of the servers (and the opponent on the same one)?"""
        if not self.urls:
            return True
        n, o = name.lower(), opp.lower() if opp else None
        return any(n in p and (o is None or o in p) for p in (self.players(u) for u in self.urls))


class Service:
    def __init__(self, path, verifier, clock=time.time):
        self.path, self.verifier, self.clock = path, verifier, clock
        self.lock = threading.RLock()
        self.open = {}                     # {name, name} -> the race of these two that isn't settled yet
        connect(path).close()

    def player(self, db, pid, name):
        now = int(self.clock())
        r = db.execute('SELECT * FROM players WHERE pid=?', (pid,)).fetchone()
        if not r:
            db.execute('INSERT INTO players (pid, name, money, created, seen) VALUES (?,?,?,?,?)', (pid, name, START_MONEY, now, now))
        elif r['name'] != name or now - r['seen'] > 60:
            db.execute('UPDATE players SET name=?, seen=? WHERE pid=?', (name, now, pid))
        return db.execute('SELECT * FROM players WHERE pid=?', (pid,)).fetchone()

    def view(self, db, r):
        rank = db.execute('SELECT COUNT(*) FROM players WHERE money>? OR (money=? AND wins>?)', (r['money'], r['money'], r['wins'])).fetchone()[0] + 1
        total = db.execute('SELECT COUNT(*) FROM players').fetchone()[0]
        return {'money': r['money'], 'wins': r['wins'], 'races': r['races'], 'streak': r['streak'], 'best': r['best'], 'rank': rank, 'total': total}

    @staticmethod
    def who(d):
        name = clean(d.get('name'))
        return name, clean(d.get('player') or name, 64)

    def me(self, d):
        name, pid = self.who(d)
        if not name or not pid:
            return 400, {'ok': False, 'error': 'missing name'}
        if not self.verifier.together(name):
            return 403, {'ok': False, 'error': 'not connected to the server'}
        with self.lock:
            db = connect(self.path)
            try:
                r = self.player(db, pid, name)
                db.commit()
                return 200, {'ok': True, 'you': self.view(db, r)}
            finally:
                db.close()

    def sweep(self, db):
        """races with one report that waited long enough are settled by it, forgotten ones are dropped"""
        now = self.clock()
        for key, g in list(self.open.items()):
            if g['done']:
                if now - g['done'] > FORGET_S:
                    del self.open[key]
            elif len(g['reports']) == 1 and now - g['reported'] >= ALONE_S:
                self.settle(db, g)
            elif now - g['at'] > FORGET_S:
                del self.open[key]

    def join(self, d):
        """A driver signs up for the race against `opp` and says what range he races for."""
        name, pid = self.who(d)
        opp = clean(d.get('opp'))
        try:
            lo, hi = int(d.get('lo')), int(d.get('hi'))
        except (TypeError, ValueError):
            return 400, {'ok': False, 'error': 'bad range'}
        if not name or not pid or not opp or opp.lower() == name.lower():
            return 400, {'ok': False, 'error': 'missing name'}
        cash = hi > 0                      # 0 = races without cash
        if cash and not (STAKE_MIN <= lo <= hi <= STAKE_MAX):
            return 422, {'ok': False, 'error': 'range is $%d to $%d' % (STAKE_MIN, STAKE_MAX)}
        if not self.verifier.together(name, opp):
            return 403, {'ok': False, 'error': 'not on the same server'}
        with self.lock:
            db = connect(self.path)
            try:
                self.sweep(db)
                r, now, key = self.player(db, pid, name), self.clock(), frozenset((name.lower(), opp.lower()))
                g = self.open.get(key)
                if g and not g['done'] and g['reports'] and g['stake'] is not None:
                    self.settle(db, g)       # these two start the next race: the last one is decided by what was said
                    r = self.player(db, pid, name)
                ident = clean(d.get('race'), 24)
                if g and g['done'] and ident and ident in g['ids']:
                    return 200, {'ok': True, 'state': 'over', 'you': self.view(db, r)}
                if not g or g['done'] or (pid not in g['side'] and (now - g['at'] > JOIN_S or len(g['side']) >= 2)) or g['reports']:
                    g = self.open[key] = {'at': now, 'side': {}, 'reports': {}, 'reported': 0, 'stake': None, 'why': '', 'done': 0, 'ids': set()}
                elif pid in g['side'] and ident not in g['ids'] and now - g['at'] > JOIN_S:      # the same two, a new race
                    g = self.open[key] = {'at': now, 'side': {}, 'reports': {}, 'reported': 0, 'stake': None, 'why': '', 'done': 0, 'ids': set()}
                g['ids'].add(ident)
                if g['stake'] is None:
                    g['side'][pid] = {'name': name, 'lo': lo if cash else 0, 'hi': hi if cash else 0}
                if len(g['side']) == 2 and g['stake'] is None:
                    g['stake'], g['why'] = self.agree(db, g)
                    g['at'] = now
                db.commit()
                out = {'ok': True, 'state': 'waiting' if g['stake'] is None else 'set', 'you': self.view(db, r)}
                if g['stake'] is not None:
                    out['stake'], out['why'] = g['stake'], g['why']
                    o = next((p for p in g['side'] if p != pid), None)
                    q = db.execute('SELECT * FROM players WHERE pid=?', (o,)).fetchone() if o else None
                    if q:
                        out['opp'] = {'money': q['money'], 'streak': q['streak'], 'wins': q['wins']}
                return 200, out
            finally:
                db.close()

    @staticmethod
    def agree(db, g):
        lows, highs = [], []
        for pid, s in g['side'].items():
            m = db.execute('SELECT money FROM players WHERE pid=?', (pid,)).fetchone()['money']
            if s['hi'] <= 0:
                return 0, 'no cash wanted'
            if m < STAKE_MIN:
                return 0, s['name'] + ' is broke'
            lows.append(min(s['lo'], m))   # someone with less than his own minimum races for all he has
            highs.append(min(s['hi'], m))
        return (min(highs), '') if min(highs) >= max(lows) else (0, 'ranges don\'t match')

    def result(self, d):
        """win = 1 (I won), 0 (I lost), -1 (nobody won / called off)"""
        name, pid = self.who(d)
        opp = clean(d.get('opp'))
        try:
            win = int(d.get('win'))
        except (TypeError, ValueError):
            return 400, {'ok': False, 'error': 'bad result'}
        if win not in (1, 0, -1) or not name or not opp:
            return 400, {'ok': False, 'error': 'bad result'}
        with self.lock:
            db = connect(self.path)
            try:
                self.sweep(db)
                g = self.open.get(frozenset((name.lower(), opp.lower())))
                if not g or pid not in g['side'] or g['stake'] is None:
                    return 404, {'ok': False, 'error': 'no such race'}
                now = self.clock()
                if not g['done']:
                    if win == 1 and now - g['at'] < MIN_RACE_S:
                        return 422, {'ok': False, 'error': 'too early'}
                    if pid not in g['reports']:
                        g['reports'][pid] = win
                        g['reported'] = g['reported'] or now
                    if len(g['reports']) == 2 or (win == 0) or now - g['reported'] >= ALONE_S:
                        self.settle(db, g)       # the loser's own word is enough
                r = self.player(db, pid, name)
                db.commit()
                out = {'ok': True, 'settled': bool(g['done']), 'you': self.view(db, r)}
                if g['done']:
                    out['delta'], out['note'] = g['delta'].get(pid, 0), g['note']
                return 200, out
            finally:
                db.close()

    def settle(self, db, g):
        now = self.clock()
        g['done'], g['delta'], g['note'] = now, {}, ''
        a, b = list(g['side'])
        ra, rb = g['reports'].get(a), g['reports'].get(b)
        winner = None
        if ra == 0 and rb != 0: winner = b
        elif rb == 0 and ra != 0: winner = a
        elif ra == 1 and rb is None: winner = a
        elif rb == 1 and ra is None: winner = b
        elif ra == 1 and rb == 1:
            g['note'] = 'both say they won'
        if ra == -1 or rb == -1:
            winner = None
        if not winner:
            if g['note']:
                log(f'{g["side"][a]["name"]} vs {g["side"][b]["name"]}: {g["note"]}, nothing moved')
            return
        loser = b if winner == a else a
        w, l = (db.execute('SELECT * FROM players WHERE pid=?', (p,)).fetchone() for p in (winner, loser))
        stake = min(g['stake'], l['money'])
        prize = 0
        if stake == 0 and w['money'] < STAKE_MIN and now - w['prize_at'] >= BROKE_EVERY_S:
            prize = BROKE_PRIZE
            db.execute('UPDATE players SET prize_at=? WHERE pid=?', (int(now), winner))
        db.execute('UPDATE players SET money=money+?, wins=wins+1, races=races+1, streak=streak+1, best=MAX(best, streak+1) WHERE pid=?', (stake + prize, winner))
        db.execute('UPDATE players SET money=money-?, races=races+1, streak=0 WHERE pid=?', (stake, loser))
        db.execute('INSERT INTO races (at, winner, loser, stake, note) VALUES (?,?,?,?,?)', (int(now), winner, loser, stake, 'broke prize' if prize else ''))
        db.commit()
        g['delta'] = {winner: stake + prize, loser: -stake}
        log(f'{w["name"]} beat {l["name"]} for ${stake}' + (f' (+${prize} street prize)' if prize else ''))

    def top(self, q):
        try:
            limit = max(1, min(50, int((q.get('limit') or ['10'])[0])))
        except ValueError:
            limit = 10
        pid = clean((q.get('player') or [''])[0], 64)
        with self.lock:
            db = connect(self.path)
            try:
                self.sweep(db)
                db.commit()
                rows = db.execute('SELECT * FROM players ORDER BY money DESC, wins DESC, created LIMIT ?', (limit,)).fetchall()
                out = [{'rank': i + 1, 'name': r['name'], 'money': r['money'], 'wins': r['wins'], 'best': r['best'], 'streak': r['streak'], 'you': r['pid'] == pid} for i, r in enumerate(rows)]
                mine = db.execute('SELECT * FROM players WHERE pid=?', (pid,)).fetchone() if pid else None
                return 200, {'ok': True, 'rows': out, 'you': self.view(db, mine) if mine else None, 'total': db.execute('SELECT COUNT(*) FROM players').fetchone()[0]}
            finally:
                db.close()


def make_handler(service):
    class Handler(BaseHTTPRequestHandler):
        server_version = 'StreetCash/1'

        def reply(self, code, obj):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            u = urlparse(self.path)
            if u.path == '/top': self.reply(*service.top(parse_qs(u.query)))
            elif u.path == '/health': self.reply(200, {'ok': True})
            else: self.reply(404, {'ok': False, 'error': 'not found'})

        def do_POST(self):
            fn = {'/me': service.me, '/join': service.join, '/result': service.result}.get(urlparse(self.path).path)
            if not fn: return self.reply(404, {'ok': False, 'error': 'not found'})
            try:
                n = int(self.headers.get('Content-Length') or 0)
                if not 0 < n <= 4096: return self.reply(400, {'ok': False, 'error': 'bad size'})
                data = json.loads(self.rfile.read(n).decode())
                if not isinstance(data, dict): raise ValueError
            except (ValueError, UnicodeDecodeError):
                return self.reply(400, {'ok': False, 'error': 'bad json'})
            try:
                self.reply(*fn(data))
            except Exception as e:
                log(f'error: {e!r}')
                self.reply(500, {'ok': False, 'error': 'server error'})

        def log_message(self, *a): pass
    return Handler


def pick(db, who):
    k = who.lower()
    rows = db.execute('SELECT * FROM players WHERE lower(name)=? OR pid=?', (k, who)).fetchall()
    if len(rows) == 1: return rows[0]
    print('no such player' if not rows else 'several players with that name, use the Steam ID: ' + ', '.join(r['pid'] for r in rows))


def show(rows):
    for i, r in enumerate(rows, 1):
        print(f'  #{i:<3} {r["name"]:<26} ${r["money"]:<9,} {r["wins"]:>4} wins of {r["races"]:<5} streak {r["streak"]} (best {r["best"]})   {r["pid"]}')
    if not rows: print('nobody yet')


def main(argv=None):
    p = argparse.ArgumentParser(description='MkElite street race cash')
    p.add_argument('--db', default=default_db())
    s = p.add_subparsers(dest='cmd', required=True)
    q = s.add_parser('serve'); q.add_argument('--host', default='0.0.0.0'); q.add_argument('--port', type=int, default=8096); q.add_argument('--verify', default=DEFAULT_VERIFY)
    q = s.add_parser('top'); q.add_argument('--limit', type=int, default=30)
    q = s.add_parser('find'); q.add_argument('player')
    s.add_parser('races')
    q = s.add_parser('money'); q.add_argument('player'); q.add_argument('amount', type=int)
    q = s.add_parser('remove'); q.add_argument('player')
    q = s.add_parser('reset'); q.add_argument('--yes', action='store_true')
    q = s.add_parser('check'); q.add_argument('--verify')
    a = p.parse_args(argv)
    if a.cmd == 'serve':
        v = Verifier(a.verify.split(','))
        httpd = ThreadingHTTPServer((a.host, a.port), make_handler(Service(a.db, v)))
        log(f'street cash on {a.host}:{a.port}, db {a.db}, verify {", ".join(v.urls) or "OFF (anyone can report races)"}')
        try: httpd.serve_forever()
        except KeyboardInterrupt: pass
        return 0
    if a.cmd == 'check':
        urls = a.verify
        if urls is None:
            try: urls = re.search(r'--verify\s+(\S+)', open(SERVICE_FILE).read()).group(1)
            except (OSError, AttributeError): urls = DEFAULT_VERIFY
        bad = 0
        for u in filter(None, urls.split(',')):
            try:
                with urllib.request.urlopen(u.rstrip('/') + '/api/details', timeout=4) as r: data = json.loads(r.read().decode('utf-8', 'replace'))
                names = [c['DriverName'] for c in ((data.get('players') or {}).get('Cars') or []) if c.get('IsConnected') and c.get('DriverName')]
                print(f'  {u:<34} ok, {len(names)} connected  {", ".join(names)}')
            except Exception as e:
                bad = 1; print(f'  {u:<34} NOT REACHABLE ({e})')
        return bad
    db = connect(a.db)
    try:
        if a.cmd == 'top': show(db.execute('SELECT * FROM players ORDER BY money DESC, wins DESC LIMIT ?', (a.limit,)).fetchall())
        elif a.cmd == 'find': show(db.execute('SELECT * FROM players WHERE lower(name) LIKE ? OR pid=? ORDER BY money DESC', (f'%{a.player.lower()}%', a.player)).fetchall())
        elif a.cmd == 'races':
            for r in db.execute('SELECT r.*, w.name wn, l.name ln FROM races r LEFT JOIN players w ON w.pid=r.winner LEFT JOIN players l ON l.pid=r.loser ORDER BY r.id DESC LIMIT 30'):
                print(f'  {time.strftime("%Y-%m-%d %H:%M", time.localtime(r["at"]))}  {r["wn"] or r["winner"]} beat {r["ln"] or r["loser"]}  ${r["stake"]:,}  {r["note"]}')
        elif a.cmd == 'money':
            r = pick(db, a.player)
            if not r or a.amount < 0: return 1
            db.execute('UPDATE players SET money=? WHERE pid=?', (a.amount, r['pid'])); db.commit(); print(f'{r["name"]}: ${r["money"]:,} -> ${a.amount:,}')
        elif a.cmd == 'remove':
            r = pick(db, a.player)
            if not r: return 1
            db.execute('DELETE FROM players WHERE pid=?', (r['pid'],)); db.commit(); print(f'removed {r["name"]}')
        elif a.cmd == 'reset':
            if not a.yes and input('Delete all players, money and races? Type yes to confirm: ').strip().lower() != 'yes': print('cancelled'); return 0
            db.execute('DELETE FROM players'); db.execute('DELETE FROM races'); db.commit(); print('wiped')
    finally:
        db.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
