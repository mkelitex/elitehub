#!/usr/bin/env python3
"""
MkElite members: players log in with Discord or Patreon, and get what their tier unlocks.

  no subscription = free      Basic = some features      Elite = everything

One file, Python 3.8+ standard library only. The secret keys of the Discord / Patreon apps stay in config.json on
this machine; the game script only ever gets a random login token and the list of what is unlocked.

While the mode is "test" (the default) only testers get an answer: for everybody else the game script stays
completely invisible.

  sudo elite-members status                     mode, testers, what is set up
  sudo elite-members selftest                   runs every login case with fake Discord / Patreon logins
  sudo elite-members setup                      enter the Discord and Patreon keys (test logins work without them)
  sudo elite-members check                      asks Discord and Patreon whether the keys are right
  sudo elite-members tester add MkElite         by driver name or Steam ID
  sudo elite-members tester remove MkElite
  sudo elite-members players                    who logged in, with what, and their tier
  sudo elite-members logout MkElite             log somebody out
  sudo elite-members features                   the features and the tier each one needs
  sudo elite-members feature drift_smoke elite "Drift smoke"      add or change one
  sudo elite-members feature drift_smoke remove
  sudo elite-members mode test | live | off     who sees it: testers only, everybody, nobody
  sudo elite-members protect                    finds the AssettoServers on this machine and locks their paid cars
  sudo elite-members unprotect                  takes that out again
  sudo elite-members cars                       which car needs which tier
  sudo elite-members car sayrx_mustang_darkhorse_blackedout elite      free, basic or elite
  sudo elite-members online                     who sits in a paid car right now, and whether he may

The car lock is enforced here, not in the player's game: AssettoServer tells this service who (Steam ID) joined in which
car, over Assetto Corsa's normal server plugin protocol, and is told to kick whoever has no right to it.
"""

import argparse
import getpass
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import struct
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlparse

VERSION = '1.1'
AGENT = 'MkEliteMembers (https://github.com/mkelitex/elitehub, %s)' % VERSION
TIERS = ('free', 'basic', 'elite')
TIER_NAMES = {'free': 'Free', 'basic': 'Basic', 'elite': 'Elite'}
PROVIDERS = ('discord', 'patreon')
PROVIDER_NAMES = {'discord': 'Discord', 'patreon': 'Patreon'}

ATTEMPT_S = 600                # a login has to be finished in 10 minutes
RECHECK_S = 600                # how often a login's tier is looked up again
GRACE_S = 72 * 3600            # Discord / Patreon not reachable: the last known tier counts this long
FORCE_GAP_S = 8                # "check again" at most this often
LOGIN_S = 180                  # somebody without the tier may sit parked in a paid car this long, to log in
AGAIN_S = 60                   # ... only this long if he was kicked out of one in the last half hour
ENDED_S = 30                   # subscription ended while driving: this long until the kick
DRIVE_KMH = 18                 # faster than this without the tier = he got round the parked car: out at once
STEAM_RE = re.compile(r'^7656\d{13}$')

DEFAULT_FEATURES = [           # placeholders until it's decided what each tier gets
    {'id': 'demo_free', 'name': 'Demo feature (everyone)', 'needs': 'free'},
    {'id': 'demo_basic_1', 'name': 'Demo feature 1 (Basic)', 'needs': 'basic'},
    {'id': 'demo_basic_2', 'name': 'Demo feature 2 (Basic)', 'needs': 'basic'},
    {'id': 'demo_elite_1', 'name': 'Demo feature 3 (Elite)', 'needs': 'elite'},
    {'id': 'demo_elite_2', 'name': 'Demo feature 4 (Elite)', 'needs': 'elite'},
]
DEFAULT_CONFIG = {
    'public_url': '',
    'mode': 'test',
    'discord': {'client_id': '', 'client_secret': '', 'guild_id': '', 'roles': {'basic': [], 'elite': []}},
    'patreon': {'client_id': '', 'client_secret': '', 'campaign_id': '', 'tiers': {'basic': [], 'elite': []}},
    'features': DEFAULT_FEATURES,
    'cars': {'mkelite_honda_nsx_streetlegends': 'basic', 'sayrx_mustang_darkhorse_blackedout': 'elite'},
}

REAL = {
    'discord': {'authorize': 'https://discord.com/oauth2/authorize', 'token': 'https://discord.com/api/oauth2/token',
                'api': 'https://discord.com/api/v10'},
    'patreon': {'authorize': 'https://www.patreon.com/oauth2/authorize', 'token': 'https://www.patreon.com/api/oauth2/token',
                'api': 'https://www.patreon.com/api/oauth2/v2'},
}


def log(msg):
    print(time.strftime('%Y-%m-%d %H:%M:%S'), msg, flush=True)


def rank(tier):
    return TIERS.index(tier) if tier in TIERS else 0


def digest(s):
    return hashlib.sha256(s.encode()).hexdigest()


def clean(s, limit=40):
    return ''.join(ch for ch in str(s or '') if ch.isprintable()).strip()[:limit]


# ---------------------------------------------------------------------------
# Settings and data
# ---------------------------------------------------------------------------
def default_dir():
    return os.environ.get('ELITE_MEMBERS_DIR') or os.path.dirname(os.path.abspath(__file__))


class Config:
    """config.json, read again whenever it changes, so commands work while the service runs."""

    def __init__(self, folder):
        self.path = os.path.join(folder, 'config.json')
        self.stamp, self.data = None, None
        self.lock = threading.Lock()

    def get(self):
        with self.lock:
            try:
                st = os.stat(self.path)
                stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
            except OSError:
                stamp = None
            if self.data is None or stamp != self.stamp:
                d = json.loads(json.dumps(DEFAULT_CONFIG))
                if stamp:
                    try:
                        with open(self.path, encoding='utf-8') as f:
                            saved = json.load(f)
                        for k, v in saved.items():
                            if isinstance(v, dict) and isinstance(d.get(k), dict):
                                d[k].update(v)
                            else:
                                d[k] = v
                    except (ValueError, OSError) as e:
                        log(f'config.json could not be read ({e}); ' + ('keeping the last good one' if self.data else 'using defaults'))
                        if self.data:
                            self.stamp = stamp
                            return self.data
                self.data, self.stamp = d, stamp
            return self.data

    def save(self, d):
        tmp = self.path + '.new'
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)      # keys inside: nobody else may read it
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(d, f, indent=2)
        os.replace(tmp, self.path)


def connect(folder):
    path = os.path.join(folder, 'members.db')
    if not os.path.exists(path):
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600))
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA journal_mode=WAL')
    db.executescript('''
      CREATE TABLE IF NOT EXISTS profiles (
        id INTEGER PRIMARY KEY AUTOINCREMENT, token TEXT NOT NULL UNIQUE, player TEXT NOT NULL, name TEXT NOT NULL,
        created INTEGER NOT NULL, seen INTEGER NOT NULL, preview TEXT NOT NULL DEFAULT '');
      CREATE TABLE IF NOT EXISTS links (
        provider TEXT NOT NULL, account TEXT NOT NULL, profile INTEGER NOT NULL, name TEXT NOT NULL DEFAULT '',
        tier TEXT NOT NULL, note TEXT NOT NULL DEFAULT '', checked INTEGER NOT NULL, good INTEGER NOT NULL,
        access TEXT NOT NULL DEFAULT '', refresh TEXT NOT NULL DEFAULT '', expires INTEGER NOT NULL DEFAULT 0,
        broken INTEGER NOT NULL DEFAULT 0, sim INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (provider, account));
      CREATE TABLE IF NOT EXISTS testers (id TEXT NOT NULL DEFAULT '', name TEXT NOT NULL DEFAULT '');
    ''')
    return db


# ---------------------------------------------------------------------------
# Talking to Discord and Patreon
# ---------------------------------------------------------------------------
class Unreachable(Exception):
    """no usable answer: try again later, nobody loses anything"""


class Denied(Exception):
    """the login itself is not valid (any more)"""


def fetch(method, url, headers=None, form=None):
    """(status, data) of a JSON answer"""
    body = urlencode(form).encode() if form is not None else None
    h = {'User-Agent': AGENT, 'Accept': 'application/json'}
    if body is not None:
        h['Content-Type'] = 'application/x-www-form-urlencoded'
    h.update(headers or {})
    req = urllib.request.Request(url, data=body, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=12) as r:
            status, raw = r.status, r.read(1 << 20)
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read(1 << 16)
    except (OSError, ValueError) as e:
        raise Unreachable(str(e))
    if status == 429 or status >= 500:
        raise Unreachable('answered %d' % status)
    try:
        return status, json.loads(raw.decode('utf-8', 'replace'))
    except ValueError:
        if status < 400:
            raise Unreachable('unreadable answer')
        return status, {}


def token_request(provider, base, cfg, form):
    form = dict(form, client_id=cfg['client_id'], client_secret=cfg['client_secret'])
    status, d = fetch('POST', base['token'], form=form)
    if status != 200 or not isinstance(d, dict) or not d.get('access_token'):
        raise Denied(str((d or {}).get('error') or status))
    return {'access': str(d['access_token']), 'refresh': str(d.get('refresh_token') or ''),
            'expires': int(time.time()) + int(d.get('expires_in') or 86400)}


def look_up_discord(base, cfg, access):
    """who is it, and which tier do the roles on the server give"""
    auth = {'Authorization': 'Bearer ' + access}
    status, me = fetch('GET', base['api'] + '/users/@me', auth)
    if status in (401, 403):
        raise Denied('login expired')
    if status != 200 or not me.get('id'):
        raise Unreachable('user: answered %d' % status)
    who = {'account': str(me['id']), 'name': clean(me.get('global_name') or me.get('username'))}
    status, m = fetch('GET', base['api'] + '/users/@me/guilds/%s/member' % cfg['guild_id'], auth)
    if status == 404:
        return dict(who, tier='free', note='not in the Discord server')
    if status in (401, 403):
        raise Denied('login expired')
    if status != 200 or not isinstance(m.get('roles'), list):
        raise Unreachable('member: answered %d' % status)
    roles = {str(r) for r in m['roles']}
    for tier in ('elite', 'basic'):
        if roles & {str(r) for r in cfg['roles'].get(tier) or []}:
            return dict(who, tier=tier, note=TIER_NAMES[tier] + ' role')
    return dict(who, tier='free', note='in the server, no paid role')


def look_up_patreon(base, cfg, access):
    """who is it, and which of this creator's tiers is paid for right now"""
    auth = {'Authorization': 'Bearer ' + access}
    fields = {'fields[member]': 'patron_status', 'fields[tier]': 'title', 'fields[user]': 'full_name'}
    inc = 'memberships.campaign,memberships.currently_entitled_tiers'
    status, d = fetch('GET', base['api'] + '/identity?' + urlencode(dict(fields, include=inc + ',campaign')), auth)
    if status not in (200, 401):            # the "own campaign" part is only there to recognise the creator
        status, d = fetch('GET', base['api'] + '/identity?' + urlencode(dict(fields, include=inc)), auth)
    if status in (401, 403):
        raise Denied('login expired')
    user = d.get('data') if isinstance(d, dict) else None
    if status != 200 or not isinstance(user, dict) or not user.get('id'):
        raise Unreachable('identity: answered %d' % status)

    def rel(o, name):
        v = ((o.get('relationships') or {}).get(name) or {}).get('data')
        return v if isinstance(v, list) else [v] if isinstance(v, dict) else []

    who = {'account': str(user['id']), 'name': clean((user.get('attributes') or {}).get('full_name') or 'Patreon member')}
    mine = str(cfg['campaign_id'])
    if mine and any(str(c.get('id')) == mine for c in rel(user, 'campaign')):
        return dict(who, tier='elite', note='the creator')
    included = d.get('included') or []
    titles = {str(i.get('id')): str((i.get('attributes') or {}).get('title') or '') for i in included if i.get('type') == 'tier'}
    member, best = False, 'free'
    for m in included:
        if m.get('type') != 'member' or not any(str(c.get('id')) == mine for c in rel(m, 'campaign')):
            continue                        # a membership of some other creator counts for nothing
        member = True
        for t in rel(m, 'currently_entitled_tiers'):
            tid = str(t.get('id'))
            for tier in ('basic', 'elite'):
                wanted = {str(x).strip().lower() for x in cfg['tiers'].get(tier) or []}
                if (tid in wanted or titles.get(tid, '').strip().lower() in wanted - {''}) and rank(tier) > rank(best):
                    best = tier
    if best != 'free':
        return dict(who, tier=best, note=TIER_NAMES[best] + ' member')
    return dict(who, tier='free', note='no paid tier right now' if member else 'not a member yet')


LOOK_UP = {'discord': look_up_discord, 'patreon': look_up_patreon}
SCOPES = {'discord': 'identify guilds.members.read', 'patreon': 'identity identity.memberships'}


# ---------------------------------------------------------------------------
# Fake Discord and Patreon for test logins. They take the same way as real ones: a page to agree on, a code, a token,
# then the questions for account, roles and memberships. Only testers in test mode can start one.
# ---------------------------------------------------------------------------
SIM_CFG = {
    'discord': {'client_id': 'sim-client', 'client_secret': 'sim-secret', 'guild_id': '1000', 'roles': {'basic': ['2001'], 'elite': ['2002']}},
    'patreon': {'client_id': 'sim-client', 'client_secret': 'sim-secret', 'campaign_id': '3000', 'tiers': {'basic': ['Basic'], 'elite': ['4002']}},
}
SIM_CASES = {
    'discord': [('elite', 'Has the Elite role'), ('basic', 'Has the Basic role'), ('both', 'Has both roles'),
                ('norole', 'In the server, no paid role'), ('outside', 'Not in the Discord server')],
    'patreon': [('elite', 'Pays for the Elite tier'), ('basic', 'Pays for the Basic tier'), ('former', 'Subscription ended'),
                ('other', 'Pays another creator only'), ('stranger', 'Never subscribed to anybody'), ('creator', 'You, the creator')],
}
SIM_EXPECT = {'elite': 'elite', 'both': 'elite', 'creator': 'elite', 'basic': 'basic'}


def sim_answer(provider, path, query, headers, form):
    """the fake services' server side: (status, data)"""
    cfg = SIM_CFG[provider]
    if path == 'token':
        if form.get('client_id') != cfg['client_id'] or form.get('client_secret') != cfg['client_secret']:
            return 401, {'error': 'invalid_client'}
        code = form.get('code') if form.get('grant_type') == 'authorization_code' else form.get('refresh_token')
        m = re.match(r'^sim-(?:code|refresh)-([a-z]+)-(\w+)$', str(code or ''))
        if not m:
            return 400, {'error': 'invalid_grant'}
        if form.get('grant_type') == 'authorization_code' and not str(form.get('redirect_uri', '')).endswith('/cb/' + provider):
            return 400, {'error': 'invalid_request'}
        return 200, {'access_token': 'sim-access-%s-%s' % m.groups(), 'refresh_token': 'sim-refresh-%s-%s' % m.groups(),
                     'expires_in': 604800, 'token_type': 'Bearer'}
    m = re.match(r'^Bearer sim-access-([a-z]+)-(\w+)$', headers.get('Authorization') or '')
    if not m:
        return 401, {'message': '401: Unauthorized', 'code': 0}
    case, user = m.groups()
    if provider == 'discord':
        if path == 'users/@me':
            return 200, {'id': 'sim' + user, 'username': 'testuser', 'global_name': 'Test user'}
        if path == 'users/@me/guilds/1000/member':
            if case == 'outside':
                return 404, {'message': 'Unknown Guild', 'code': 10004}
            return 200, {'user': {'id': 'sim' + user}, 'roles': ['999'] + {'elite': ['2002'], 'basic': ['2001'], 'both': ['2001', '2002']}.get(case, [])}
        return 404, {'message': 'Unknown Guild', 'code': 10004}
    if path == 'identity':
        def member(mid, campaign, tiers, status):
            return {'type': 'member', 'id': mid, 'attributes': {'patron_status': status}, 'relationships': {
                'campaign': {'data': {'type': 'campaign', 'id': campaign}},
                'currently_entitled_tiers': {'data': [{'type': 'tier', 'id': t} for t in tiers]}}}
        members = {'elite': [member('m1', '3000', ['4002'], 'active_patron')], 'basic': [member('m1', '3000', ['4001'], 'active_patron')],
                   'former': [member('m1', '3000', [], 'former_patron')], 'other': [member('m9', '7777', ['4002'], 'active_patron')]}.get(case, [])
        rel = {'memberships': {'data': [{'type': 'member', 'id': x['id']} for x in members]}}
        if case == 'creator':
            rel['campaign'] = {'data': {'type': 'campaign', 'id': '3000'}}
        return 200, {'data': {'type': 'user', 'id': 'sim' + user, 'attributes': {'full_name': 'Test user'}, 'relationships': rel},
                     'included': members + [{'type': 'tier', 'id': '4001', 'attributes': {'title': 'Basic'}},
                                            {'type': 'tier', 'id': '4002', 'attributes': {'title': 'Elite'}}]}
    return 404, {}


# ---------------------------------------------------------------------------
# The service
# ---------------------------------------------------------------------------
class Service:
    def __init__(self, folder, port):
        self.folder, self.port = folder, port
        self.config = Config(folder)
        self.attempts = {}                       # secret (known to the game) -> attempt
        self.lock = threading.Lock()
        self.rate, self.busy = {}, set()
        self.now = time.time                     # the self test turns this clock
        self.guard = None
        connect(folder).close()

    # -- small things
    def public(self):
        return (self.config.get()['public_url'] or 'http://127.0.0.1:%d' % self.port).rstrip('/')

    def base(self, provider, sim):
        if not sim:
            return REAL[provider]
        inside = 'http://127.0.0.1:%d/sim/%s' % (self.port, provider)
        return {'authorize': self.public() + '/sim/%s/authorize' % provider, 'token': inside + '/token', 'api': inside}

    def keys(self, provider, sim):
        return SIM_CFG[provider] if sim else self.config.get()[provider]

    def ready(self, provider):
        c = self.config.get()[provider]
        return bool(c['client_id'] and c['client_secret'] and (c['guild_id'] if provider == 'discord' else c['campaign_id']))

    def allowed(self, ip, what, per_minute):
        with self.lock:
            t = int(time.time() // 60)
            if len(self.rate) > 5000:
                self.rate = {k: v for k, v in self.rate.items() if v[0] == t}
            k = (ip, what)
            n = self.rate.get(k, (t, 0))
            n = (t, n[1] + 1) if n[0] == t else (t, 1)
            self.rate[k] = n
            return n[1] <= per_minute

    def tester(self, db, player, name):
        """is this one of the testers? One added by driver name is tied to the first Steam ID that comes with it."""
        if not STEAM_RE.match(player):
            return False
        if db.execute('SELECT 1 FROM testers WHERE id=?', (player,)).fetchone():
            return True
        if name:
            for r in db.execute("SELECT rowid, name FROM testers WHERE id=''").fetchall():
                if r['name'].lower() == name.lower():
                    db.execute("UPDATE testers SET id=? WHERE rowid=? AND id=''", (player, r['rowid']))
                    db.commit()
                    log(f'tester {name} is Steam ID {player}')
                    return True
        return False

    def visible(self, db, player, name):
        mode = self.config.get()['mode']
        t = self.tester(db, player, name)
        return (mode == 'live' or (mode == 'test' and t)), (t and mode != 'off')

    def profile(self, db, token):
        return db.execute('SELECT * FROM profiles WHERE token=?', (digest(token),)).fetchone() if token else None

    def new_profile(self, db, player, name):
        token = secrets.token_urlsafe(32)
        now = int(self.now())
        cur = db.execute('INSERT INTO profiles (token, player, name, created, seen) VALUES (?,?,?,?,?)', (digest(token), player, name, now, now))
        return cur.lastrowid, token

    # -- what somebody has
    def describe(self, db, p):
        cfg, now = self.config.get(), self.now()
        test = self.tester(db, p['player'], '') and cfg['mode'] != 'off'
        links, tier = [], 'free'
        for l in db.execute('SELECT * FROM links WHERE profile=? ORDER BY provider', (p['id'],)):
            if l['sim'] and not test:
                continue
            t, note = l['tier'], l['note']
            if l['broken']:
                t, note = 'free', 'please log in again'
            elif now - l['good'] > GRACE_S:
                t, note = 'free', PROVIDER_NAMES[l['provider']] + ' could not be reached for days'
            links.append({'provider': l['provider'], 'name': l['name'], 'tier': t, 'note': note, 'sim': bool(l['sim']),
                          'checked': max(0, int(now - l['good']))})
            tier = t if rank(t) > rank(tier) else tier
        real, preview = tier, p['preview'] if test and p['preview'] in TIERS else ''
        tier = preview or tier
        return {'tier': tier, 'tierName': TIER_NAMES[tier], 'realTier': real, 'preview': preview, 'links': links,
                'features': [{'id': f['id'], 'name': f['name'], 'needs': f['needs'], 'on': rank(tier) >= rank(f['needs'])}
                             for f in cfg['features'] if f.get('needs') in TIERS]}

    def cars(self):
        return {str(k).lower(): v for k, v in self.config.get()['cars'].items() if v in ('basic', 'elite')}

    def of_player(self, db, player):
        """what this Steam ID has, from any login ever made for it. (the profile, its description)"""
        best = None
        for p in db.execute('SELECT * FROM profiles WHERE player=? ORDER BY seen DESC', (player,)).fetchall():
            me = self.describe(db, p)
            if me['preview']:
                return p, me
            if not best or rank(me['tier']) > rank(best[1]['tier']):
                best = p, me
        return best or (None, None)

    def recheck_player(self, player):
        """asks Discord / Patreon again about everything this player logged in with (at most every RECHECK_S)"""
        db = connect(self.folder)
        try:
            links = db.execute('SELECT provider, account FROM links WHERE profile IN (SELECT id FROM profiles WHERE player=?)', (player,)).fetchall()
        finally:
            db.close()
        for l in links:
            self.check_link(l['provider'], l['account'])

    def logging_in(self, player):
        with self.lock:
            return any(a['player'] == player and a['state'] == 'waiting' and a.get('oauth') is not None and self.now() - a['born'] < ATTEMPT_S for a in self.attempts.values())

    def check_link(self, provider, account, force=False):
        """asks Discord / Patreon again. Trouble on their side changes nothing, a real "no" does."""
        key = (provider, account)
        with self.lock:
            if key in self.busy:
                return
            self.busy.add(key)
        try:
            db = connect(self.folder)
            try:
                l = db.execute('SELECT * FROM links WHERE provider=? AND account=?', key).fetchone()
                now = int(self.now())
                if not l or l['broken'] or now - l['checked'] < (FORCE_GAP_S if force else RECHECK_S):
                    return
                base, cfg = self.base(provider, l['sim']), self.keys(provider, l['sim'])
                # noted first, so an outage doesn't mean a question every few seconds
                db.execute('UPDATE links SET checked=? WHERE provider=? AND account=?', (now, *key))
                db.commit()
                access = l['access']

                def renew():
                    if not l['refresh']:
                        raise Denied('login expired')
                    t = token_request(provider, base, cfg, {'grant_type': 'refresh_token', 'refresh_token': l['refresh']})
                    db.execute('UPDATE links SET access=?, refresh=?, expires=? WHERE provider=? AND account=?',
                               (t['access'], t['refresh'] or l['refresh'], t['expires'], *key))
                    db.commit()
                    return t['access']
                try:
                    fresh = l['expires'] - now > 600
                    if not fresh:
                        access = renew()
                    try:
                        who = LOOK_UP[provider](base, cfg, access)
                    except Denied:
                        if not fresh:
                            raise
                        who = LOOK_UP[provider](base, cfg, renew())
                    db.execute('UPDATE links SET tier=?, note=?, name=?, good=? WHERE provider=? AND account=?',
                               (who['tier'], who['note'], who['name'], now, *key))
                    if who['tier'] != l['tier']:
                        log(f"{provider} {who['name']}: {l['tier']} -> {who['tier']}")
                except Denied as e:
                    if str(e) in ('invalid_client', 'unauthorized_client'):        # our keys are wrong, not their login
                        log(f'{provider}: keys refused ({e}); run: sudo elite-members check')
                    else:
                        db.execute('UPDATE links SET broken=1 WHERE provider=? AND account=?', key)
                        log(f"{provider} {l['name']}: login no longer valid ({e})")
                except Unreachable as e:
                    log(f'{provider} not reachable: {e}')
                db.commit()
            finally:
                db.close()
        finally:
            with self.lock:
                self.busy.discard(key)

    # -- what the game asks
    def hello(self, d):
        player, name, token = clean(d.get('player'), 32), clean(d.get('name')), str(d.get('token') or '')[:100]
        db = connect(self.folder)
        try:
            show, test = self.visible(db, player, name)
            if not show:
                return 200, {'ok': True, 'show': False}
            out = {'ok': True, 'show': True, 'tester': test, 'version': VERSION, 'mode': self.config.get()['mode'],
                   'providers': [{'id': p, 'name': PROVIDER_NAMES[p], 'ready': self.ready(p)} for p in PROVIDERS]}
            p = self.profile(db, token)
            if p and p['player'] == player:
                db.execute('UPDATE profiles SET seen=?, name=? WHERE id=?', (int(self.now()), name or p['name'], p['id']))
                db.commit()
                due = [l for l in db.execute('SELECT * FROM links WHERE profile=? AND broken=0', (p['id'],))
                       if self.now() - l['checked'] >= RECHECK_S]
                if d.get('force'):
                    for l in db.execute('SELECT provider, account FROM links WHERE profile=?', (p['id'],)).fetchall():
                        self.check_link(l['provider'], l['account'], True)
                else:
                    for l in due:                # in the background: the game gets its answer now, the news next time
                        threading.Thread(target=self.check_link, args=(l['provider'], l['account']), daemon=True).start()
                out['me'] = self.describe(db, p)
            elif token:
                out['forget'] = True             # logged out here, or used from another Steam account
            if 'me' not in out and STEAM_RE.match(player):
                # new PC, new install: his login is known by the Steam ID. Only the tier is told, not the account names
                _, me = self.of_player(db, player)
                if me and me['links']:
                    out['me'] = dict(me, links=[dict(l, name='logged in') for l in me['links']])
            out['cars'] = self.cars()
            if self.guard:
                out['guard'] = self.guard.told(player)
            if 'me' not in out:
                out['guest'] = {'tier': 'free', 'tierName': 'Free', 'realTier': 'free', 'preview': '', 'links': [],
                                'features': [dict(id=f['id'], name=f['name'], needs=f['needs'], on=f['needs'] == 'free')
                                             for f in self.config.get()['features'] if f.get('needs') in TIERS]}
            return 200, out
        finally:
            db.close()

    def start(self, d):
        player, name, provider = clean(d.get('player'), 32), clean(d.get('name')), d.get('provider')
        sim = d.get('sim') is True
        if provider not in PROVIDERS or not STEAM_RE.match(player):
            return 400, {'ok': False, 'error': 'bad request'}
        db = connect(self.folder)
        try:
            show, test = self.visible(db, player, name)
            if not show or (sim and not test):
                return 403, {'ok': False, 'error': 'not available'}
            if not sim and not self.ready(provider):
                return 409, {'ok': False, 'error': PROVIDER_NAMES[provider] + ' login is not set up yet'}
            p = self.profile(db, str(d.get('token') or '')[:100])
            a = {'secret': secrets.token_urlsafe(24), 'pub': secrets.token_urlsafe(9), 'provider': provider, 'sim': sim, 'player': player,
                 'name': name, 'code': '%04d' % secrets.randbelow(10000), 'born': self.now(), 'state': 'waiting',
                 'profile': p['id'] if p and p['player'] == player else None}
            with self.lock:
                self.attempts = {k: v for k, v in self.attempts.items() if self.now() - v['born'] < ATTEMPT_S}
                if len(self.attempts) >= 2000:
                    return 503, {'ok': False, 'error': 'too many logins right now'}
                self.attempts[a['secret']] = a
            return 200, {'ok': True, 'attempt': a['secret'], 'url': self.public() + '/l/' + a['pub'], 'code': a['code'], 'seconds': ATTEMPT_S}
        finally:
            db.close()

    def poll(self, d):
        with self.lock:
            a = self.attempts.get(str(d.get('attempt') or ''))
            if a and self.now() - a['born'] >= ATTEMPT_S:
                a = None
            if not a:
                return 200, {'ok': True, 'state': 'expired'}
            if a['state'] in ('done', 'failed'):
                del self.attempts[a['secret']]
            return 200, dict({'ok': True, 'state': a['state']}, **a.get('result', {}))

    def logout(self, d):
        db = connect(self.folder)
        try:
            p = self.profile(db, str(d.get('token') or '')[:100])
            if not p:
                return 409, {'ok': False, 'error': 'Log in once on this PC first, then you can log out'}
            for q in db.execute('SELECT id FROM profiles WHERE player=? OR id=?', (p['player'], p['id'])).fetchall():
                db.execute('DELETE FROM links WHERE profile=?', (q['id'],))
                db.execute('DELETE FROM profiles WHERE id=?', (q['id'],))
            db.commit()
            log(f"{p['name']} logged out")
            return 200, {'ok': True}
        finally:
            db.close()

    def preview(self, d):
        """testers: pretend to have a tier ('' = the real one again)"""
        player, name, tier = clean(d.get('player'), 32), clean(d.get('name')), d.get('tier')
        db = connect(self.folder)
        try:
            show, test = self.visible(db, player, name)
            if not (show and test) or tier not in TIERS + ('',):
                return 403, {'ok': False, 'error': 'not available'}
            p, token = self.profile(db, str(d.get('token') or '')[:100]), None
            if not p or p['player'] != player:
                pid, token = self.new_profile(db, player, name)
            else:
                pid = p['id']
            db.execute('UPDATE profiles SET preview=? WHERE id=?', (tier, pid))
            db.commit()
            out = {'ok': True, 'me': self.describe(db, db.execute('SELECT * FROM profiles WHERE id=?', (pid,)).fetchone())}
            if token:
                out['token'] = token
            return 200, out
        finally:
            db.close()

    # -- what the browser asks
    def by(self, field, value):
        with self.lock:
            for a in self.attempts.values():
                if value and hmac.compare_digest(str(a.get(field) or ''), value) and self.now() - a['born'] < ATTEMPT_S:
                    return a
        return None

    def go(self, pub):
        """on to Discord / Patreon: (address, cookie)"""
        a = self.by('pub', pub)
        if not a or a['state'] != 'waiting':
            return None
        a['oauth'], cookie = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
        a['cookie'] = digest(cookie)             # only the browser that said yes can finish it
        q = {'response_type': 'code', 'client_id': self.keys(a['provider'], a['sim'])['client_id'],
             'redirect_uri': self.public() + '/cb/' + a['provider'], 'scope': SCOPES[a['provider']], 'state': a['oauth']}
        return self.base(a['provider'], a['sim'])['authorize'] + '?' + urlencode(q, quote_via=urllib.parse.quote), cookie

    def finish(self, provider, q, cookie):
        """back from Discord / Patreon: (title, text, tier or None)"""
        a = self.by('oauth', q.get('state', ''))
        if not a or a['provider'] != provider or a['state'] != 'waiting' or digest(cookie or '') != a.get('cookie'):
            return 'This login has expired', 'Start it again from the game.', None
        a['oauth'] = None                        # each one works once
        P = PROVIDER_NAMES[provider]

        def fail(title, text):
            a['result'], a['state'] = {'error': title}, 'failed'
            return title, text, None
        if q.get('error') or not q.get('code'):
            return fail('Login cancelled', f'{P} was not connected. You can try again from the game.')
        base, cfg = self.base(provider, a['sim']), self.keys(provider, a['sim'])
        try:
            t = token_request(provider, base, cfg, {'grant_type': 'authorization_code', 'code': q['code'],
                                                    'redirect_uri': self.public() + '/cb/' + provider})
            who = LOOK_UP[provider](base, cfg, t['access'])
        except Denied as e:
            log(f'{provider} login refused: {e}')
            return fail(f'{P} refused the login', 'Please try again from the game.')
        except Unreachable as e:
            log(f'{provider} not reachable: {e}')
            return fail(f'{P} is not answering', 'Please try again in a few minutes.')
        db = connect(self.folder)
        try:
            now, token = int(self.now()), None
            p = db.execute('SELECT * FROM profiles WHERE id=?', (a['profile'],)).fetchone() if a['profile'] else None
            if p:
                pid = p['id']
            else:
                pid, token = self.new_profile(db, a['player'], a['name'])
            # one Discord / Patreon account = one player: the newest login counts, an older one elsewhere ends
            old = db.execute('SELECT profile FROM links WHERE provider=? AND account=?', (provider, who['account'])).fetchone()
            db.execute('DELETE FROM links WHERE provider=? AND (account=? OR profile=?)', (provider, who['account'], pid))
            if old and old['profile'] != pid:
                db.execute('DELETE FROM profiles WHERE id=? AND NOT EXISTS (SELECT 1 FROM links WHERE profile=?)', (old['profile'], old['profile']))
            db.execute('INSERT INTO links (provider, account, profile, name, tier, note, checked, good, access, refresh, expires, sim) '
                       'VALUES (?,?,?,?,?,?,?,?,?,?,?,?)', (provider, who['account'], pid, who['name'], who['tier'], who['note'], now, now,
                                                            t['access'], t['refresh'], t['expires'], int(a['sim'])))
            db.execute("UPDATE profiles SET preview='' WHERE id=?", (pid,))
            db.commit()
            me = self.describe(db, db.execute('SELECT * FROM profiles WHERE id=?', (pid,)).fetchone())
        finally:
            db.close()
        a['result'] = {'me': me}
        if token:
            a['result']['token'] = token
        a['state'] = 'done'
        log(f"{a['name']} ({a['player']}) logged in with {'TEST ' if a['sim'] else ''}{provider} as {who['name']}: {who['tier']} ({who['note']})")
        return f"You're in, {who['name']}", who['note'][:1].upper() + who['note'][1:] + '. You can close this page and go back to the game.', me['realTier']


# ---------------------------------------------------------------------------
# The guard: watches the paid cars of every AssettoServer on this machine
# ---------------------------------------------------------------------------
class Reader:
    def __init__(self, b):
        self.b, self.i = b, 0

    def take(self, n):
        if self.i + n > len(self.b):
            raise ValueError('short packet')
        self.i += n
        return self.b[self.i - n:self.i]

    def byte(self):
        return self.take(1)[0]

    def text(self):
        return self.take(self.byte()).decode('utf-8', 'replace')

    def wide(self):
        return self.take(4 * self.byte()).decode('utf-32-le', 'replace')


class Seat:
    """one player in one car of one server"""
    def __init__(self, guid, name, model, now):
        self.guid, self.name, self.model, self.since = guid, clean(name), model.lower(), now
        self.loaded = self.had = self.extended = False
        self.deadline = self.kick = None
        self.fast = self.asked = 0
        self.told, self.state = set(), ''


class Guard:
    NEW_SESSION, JOINED, LEFT, UPDATE, INFO, VERSION_, LOADED = 0x32, 0x33, 0x34, 0x35, 0x36, 0x38, 0x3A
    GET_INFO, SEND_CHAT, KICK = 0xC9, 0xCA, 0xCE

    def __init__(self, service, port):
        self.sv, self.now = service, service.now
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(('127.0.0.1', port))              # this machine only: nobody outside can talk to it
        self.sock.settimeout(0.25)
        self.servers, self.kicked, self.lock, self.stop, self.beat = {}, {}, threading.RLock(), False, 0
        service.guard = self

    def send(self, addr, *parts):
        try:
            self.sock.sendto(b''.join(parts), addr)
        except OSError:
            pass

    def chat(self, addr, sid, text):
        text = text[:200]
        self.send(addr, bytes((self.SEND_CHAT, sid, len(text))), text.encode('utf-32-le'))

    def run(self):
        while not self.stop:
            try:
                data, addr = self.sock.recvfrom(2048)
                with self.lock:
                    self.packet(addr, data)
            except (socket.timeout, ConnectionError):
                pass
            except OSError:
                if self.stop:
                    return
            except (ValueError, struct.error, IndexError):
                pass                                     # not a packet we know
            if abs(self.now() - self.beat) >= 1:
                self.beat = self.now()
                try:
                    with self.lock:
                        self.tick()
                except Exception as e:
                    log(f'guard: {type(e).__name__}: {e}')

    def packet(self, addr, data):
        r = Reader(data)
        kind = r.byte()
        if kind == self.VERSION_:                        # the server has just started: nobody is on it yet
            self.servers[addr] = {}
            log(f'guard: a server on this machine is connected (plugin port {addr[1]})')
            return
        seats = self.servers.setdefault(addr, {})
        if kind == self.JOINED:
            name, guid, sid = r.wide(), r.wide(), r.byte()
            seats[sid] = Seat(guid, name, r.text(), self.now())
        elif kind == self.LEFT:
            r.wide(), r.wide()
            seats.pop(r.byte(), None)
        elif kind == self.LOADED:
            sid = r.byte()
            if sid in seats:
                seats[sid].loaded = True
        elif kind == self.UPDATE:
            sid = r.byte()
            r.take(12)
            v = struct.unpack('<3f', r.take(12))
            seat = seats.get(sid)
            if seat is None:                             # this service was restarted meanwhile: ask who that is
                self.send(addr, bytes((self.GET_INFO, sid)))
                return
            seat.loaded = True
            kmh = 3.6 * sum(x * x for x in v) ** 0.5
            seat.fast = seat.fast + 1 if kmh > DRIVE_KMH else 0
        elif kind == self.INFO:
            sid, on, model = r.byte(), r.byte(), r.wide()
            r.wide()
            name, _, guid = r.wide(), r.wide(), r.wide()
            if on and guid and (sid not in seats or seats[sid].guid != guid):
                seats[sid] = Seat(guid, name, model, self.now())
                seats[sid].loaded = True

    def tick(self):
        cars, mode, now, db = self.sv.cars(), self.sv.config.get()['mode'], self.now(), None
        self.kicked = {g: t for g, t in self.kicked.items() if now - t < 1800}
        try:
            for addr, seats in self.servers.items():
                for sid, seat in seats.items():
                    need = cars.get(seat.model)
                    if not need or mode == 'off':
                        seat.deadline, seat.state = None, ''
                        continue
                    db = db or connect(self.sv.folder)
                    if mode != 'live' and not self.sv.tester(db, seat.guid, seat.name):
                        seat.deadline, seat.state = None, ''
                        continue
                    self.judge(db, addr, sid, seat, need, now)
        finally:
            if db:
                db.close()

    def judge(self, db, addr, sid, seat, need, now):
        N = TIER_NAMES[need]
        _, me = self.sv.of_player(db, seat.guid)
        if me and me['links'] and now - seat.asked >= RECHECK_S:
            seat.asked = now                             # in the background; the answer counts from the next second on
            threading.Thread(target=self.sv.recheck_player, args=(seat.guid,), daemon=True).start()
        if me and rank(me['tier']) >= rank(need):
            if seat.deadline:
                self.chat(addr, sid, f'{N} confirmed. Have fun!')
            seat.had, seat.deadline, seat.state, seat.extended = True, None, 'ok', False
            seat.told = set()
            return
        seat.state = 'waiting'
        if not seat.loaded:
            return
        if seat.deadline is None:
            grace = ENDED_S if seat.had else AGAIN_S if seat.guid in self.kicked else LOGIN_S
            seat.deadline = now + grace
            if seat.had:
                self.chat(addr, sid, f'Your {N} membership is no longer active. You will be removed from this car in {grace} seconds.')
                log(f'guard: {seat.name} ({seat.guid}) lost {N} while in {seat.model}')
            else:
                self.chat(addr, sid, f'This car needs {N}. Log in with the window on your screen within {grace} seconds, or join in a free car.')
        if not seat.had and not seat.extended and self.sv.logging_in(seat.guid):
            seat.extended = True                         # he is on the Discord / Patreon page right now
            seat.deadline = max(seat.deadline, now + 120)
        if seat.fast >= 3 and not seat.had and 'drive' not in seat.told:
            seat.told.add('drive')                       # (a push from another car is over sooner)
            seat.deadline = min(seat.deadline, now + 3)
            self.chat(addr, sid, f'This car can\'t be driven without {N}.')
        left = seat.deadline - now
        for mark in (60, 15):
            if left <= mark and mark not in seat.told:
                seat.told.add(mark)
                if left > mark - 5 and not seat.had:
                    self.chat(addr, sid, f'{mark} seconds left to log in.')
        if left <= 0 and (seat.kick is None or now - seat.kick >= 5):
            if seat.kick is None:
                log(f'guard: kicked {seat.name} ({seat.guid}) from {seat.model}: needs {N}, has {TIER_NAMES[me["tier"]] if me else "no login"}')
            seat.kick = now
            self.kicked[seat.guid] = now
            self.send(addr, bytes((self.KICK, sid)))

    def told(self, player):
        """for the player's own window: how long he may stay"""
        with self.lock:
            for seats in self.servers.values():
                for seat in seats.values():
                    if seat.guid == player and seat.state:
                        return {'on': True, 'left': None if seat.deadline is None else max(0, int(seat.deadline - self.now()))}
            return {'on': bool(self.servers)}

    def online(self):
        cars = self.sv.cars()
        with self.lock:
            return {'servers': len(self.servers), 'seats': [{'name': x.name, 'id': x.guid, 'car': x.model, 'needs': cars[x.model], 'state': x.state or 'not checked (test mode)',
                                                             'left': None if x.deadline is None else max(0, int(x.deadline - self.now()))}
                                                            for seats in self.servers.values() for x in seats.values() if x.model in cars]}

    def close(self):
        self.stop = True
        self.sock.close()


# ---------------------------------------------------------------------------
# protect: puts the lock into the settings of the AssettoServers on this machine
# ---------------------------------------------------------------------------
SCRIPT_URL = 'https://raw.githubusercontent.com/mkelitex/elitehub/refs/heads/main/elite_members'


def running_servers():
    """settings folders of the AssettoServers that run right now"""
    found = []
    for pid in filter(str.isdigit, os.listdir('/proc')):
        try:
            args = open(f'/proc/{pid}/cmdline', 'rb').read().decode('utf-8', 'replace').split('\0')
            if not any(os.path.basename(a) in ('AssettoServer', 'AssettoServer.dll') for a in args[:2]):
                continue
            cwd, cfg = os.readlink(f'/proc/{pid}/cwd'), 'cfg'
            for i, a in enumerate(args[:-1]):
                if a in ('-p', '--preset') and args[i + 1]:
                    cfg = os.path.join('presets', args[i + 1])
            folder = os.path.join(cwd, cfg)
            if os.path.isfile(os.path.join(folder, 'server_cfg.ini')) and folder not in found:
                found.append(folder)
        except OSError:
            continue
    return sorted(found)


def settings_folder(path):
    path = os.path.abspath(os.path.expanduser(path))
    for p in (path, os.path.join(path, 'cfg'), os.path.dirname(path)):
        if os.path.isfile(os.path.join(p, 'server_cfg.ini')):
            return p
    return None


def read_text(path):
    with open(path, 'rb') as f:
        return f.read().decode('utf-8-sig', 'surrogateescape')


def write_text(path, text):
    """in place, so owner and rights stay; the first version is kept next to it"""
    if os.path.exists(path) and not os.path.exists(path + '.before-members'):
        shutil.copy2(path, path + '.before-members')
    with open(path, 'wb') as f:
        f.write(text.encode('utf-8', 'surrogateescape'))


def ini_get(text, section, key):
    inside = False
    for line in text.splitlines():
        t = line.strip()
        if t.startswith('['):
            inside = t[1:].split(']')[0].strip().upper() == section
        elif inside and t.split('=')[0].strip().upper() == key and '=' in t:
            return t.split('=', 1)[1].split(';')[0].strip()
    return ''


def ini_set(text, section, values):
    nl = '\r\n' if '\r\n' in text else '\n'
    out, inside, todo = [], False, dict(values)

    def rest():
        at = len(out)
        while at and not out[at - 1].strip():
            at -= 1
        out[at:at] = [f'{k}={v}' for k, v in todo.items()]
        todo.clear()
    for line in text.splitlines():
        t = line.strip()
        if t.startswith('['):
            if inside:
                rest()
            inside = t[1:].split(']')[0].strip().upper() == section
        elif inside and '=' in t and t.split('=')[0].strip().upper() in values:
            k = t.split('=')[0].strip().upper()
            if k in todo:
                out.append(f'{k}={todo.pop(k)}')
            continue
        out.append(line)
    if inside:
        rest()
    if todo:
        raise ValueError(f'no [{section}] in it')
    return nl.join(out) + nl


def without_script(text):
    """csp_extra_options.ini without our script's section"""
    parts = re.split(r'(?m)^(?=[ \t]*\[)', text)
    return ''.join(p for p in parts if not (p.lstrip().upper().startswith('[SCRIPT_') and re.search(r'(?m)^\s*SCRIPT\s*=.*/elite_members\b', p)))


def free_udp_port(folder, taken):
    p = 20000 + int(digest(folder)[:6], 16) % 9000
    while True:
        if p not in taken:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as x:
                try:
                    x.bind(('0.0.0.0', p))
                    return p
                except OSError:
                    pass
        p += 1


LEGACY = re.compile(r'(?im)^EnableLegacyPluginInterface[ \t]*:[ \t]*([^\s#]*)[^\r\n]*')


def plugin_port(folder, on=None):                        # AssettoServer's own switch for its plugin port; on=None only looks
    path = os.path.join(folder, 'extra_cfg.yml')
    text = read_text(path) if os.path.exists(path) else ''
    m = LEGACY.search(text)
    if on is None:
        return bool(m) and m.group(1).lower() == 'true'
    if not m and not on:
        return
    line, nl = 'EnableLegacyPluginInterface: ' + ('true' if on else 'false'), '\r\n' if '\r\n' in text else '\n'
    if m:
        text = text[:m.start()] + line + text[m.end():]
    else:                                                # before the first setting, after comments and a leading ---
        lines, at = text.split(nl), 0
        while at < len(lines) and (not lines[at].strip() or lines[at].startswith(('#', '%', '---'))):
            at += 1
        if at == len(lines):
            at = len(lines) - (1 if lines and not lines[-1] else 0)
        text = nl.join(lines[:at] + [line] + lines[at:])
    new = not os.path.exists(path)
    write_text(path, text)
    if new:
        st = os.stat(os.path.join(folder, 'server_cfg.ini'))
        os.chown(path, st.st_uid, st.st_gid)


def protect(folder, public_url, port, taken=()):
    cfg, csp = os.path.join(folder, 'server_cfg.ini'), os.path.join(folder, 'csp_extra_options.ini')
    text, ours = read_text(cfg), f'127.0.0.1:{port}'
    old, local = ini_get(text, 'SERVER', 'UDP_PLUGIN_ADDRESS'), ini_get(text, 'SERVER', 'UDP_PLUGIN_LOCAL_PORT')
    if old and old != ours and local not in ('', '0') and plugin_port(folder):
        raise ValueError(f'another tool already uses the plugin port of this server ({old}). Tell Claude which one it is.')
    if old != ours or local in ('', '0') or int(local) in taken:
        local = str(free_udp_port(folder, taken))
    write_text(cfg, ini_set(text, 'SERVER', {'UDP_PLUGIN_LOCAL_PORT': local, 'UDP_PLUGIN_ADDRESS': ours}))
    plugin_port(folder, True)
    have = read_text(csp) if os.path.exists(csp) else ''
    nl = '\r\n' if '\r\n' in have else '\n'
    rest = without_script(have).rstrip()
    write_text(csp, (rest + nl * 2 if rest else '') + nl.join(('[SCRIPT_ELITEMEMBERS]', f"SCRIPT = '{SCRIPT_URL}'", f"MEMBERS_URL = '{public_url}'", '')))
    if os.path.exists(csp) and not have:                # a new file belongs to whoever owns the settings
        st = os.stat(cfg)
        os.chown(csp, st.st_uid, st.st_gid)
    return int(local)


def unprotect(folder, port):
    cfg, csp = os.path.join(folder, 'server_cfg.ini'), os.path.join(folder, 'csp_extra_options.ini')
    text = read_text(cfg)
    if ini_get(text, 'SERVER', 'UDP_PLUGIN_ADDRESS') == f'127.0.0.1:{port}':
        write_text(cfg, ini_set(text, 'SERVER', {'UDP_PLUGIN_LOCAL_PORT': '0', 'UDP_PLUGIN_ADDRESS': ''}))
        plugin_port(folder, False)
    if os.path.exists(csp):
        have = read_text(csp)
        if without_script(have) != have:
            write_text(csp, without_script(have))


def protect_command(config, a):
    if a.folder:
        folder = settings_folder(a.folder)
        if not folder:
            print(f'No server_cfg.ini in {a.folder}')
            return 1
        chosen = [folder]
    else:
        found = running_servers()
        if not found:
            print('No running AssettoServer found. Start it first, or give its folder:\n  sudo elite-members %s "/path/to/the server"' % a.cmd)
            return 1
        chosen = found
        if len(found) > 1:
            for i, f in enumerate(found, 1):
                text = read_text(os.path.join(f, 'server_cfg.ini'))
                print(f"  {i}. {ini_get(text, 'SERVER', 'NAME') or '?'}\n     {f}")
            nums = input('Which ones? (for example 1 or 1,3 or all): ').strip().lower()
            chosen = found if nums == 'all' else [found[int(x) - 1] for x in list_of(nums) if x.isdigit() and 1 <= int(x) <= len(found)]
    if not chosen:
        print('Nothing changed.')
        return 1
    c, bad, done, taken = config.get(), 0, 0, set()
    port = a.port or urlparse(c['public_url'] or 'http://x:8096').port or 8096
    for f in set(running_servers()) - set(chosen):
        v = ini_get(read_text(os.path.join(f, 'server_cfg.ini')), 'SERVER', 'UDP_PLUGIN_LOCAL_PORT')
        taken |= {int(v)} if v.isdigit() else set()
    for f in chosen:
        name = ini_get(read_text(os.path.join(f, 'server_cfg.ini')), 'SERVER', 'NAME') or f
        try:
            if a.cmd == 'unprotect':
                unprotect(f, port)
                print(f'{name}: lock removed')
                done += 1
            else:
                if not c['public_url']:
                    raise ValueError('run "sudo elite-members url http://YOUR.IP:8096" first')
                taken.add(protect(f, c['public_url'].rstrip('/'), port, taken))
                here = read_text(os.path.join(f, 'entry_list.ini')).lower() if os.path.exists(os.path.join(f, 'entry_list.ini')) else ''
                models = {x.strip() for x in re.findall(r'(?m)^\s*model\s*=\s*(.+?)\s*$', here)}
                locked = [f'{m} ({TIER_NAMES[t]})' for m, t in c['cars'].items() if t != 'free' and m.lower() in models]
                print(f'{name}: protected. Paid cars on it: ' + (', '.join(locked) or 'none'))
                done += 1
        except (OSError, ValueError) as e:
            bad = 1
            print(f'{name}: not changed. {e}')
    if not done:
        return bad
    print('\nRestart ' + ('that server' if done == 1 else 'those servers') + ' now. The files as they were are kept next to them (.before-members).')
    if a.cmd == 'protect':
        print({'test': 'Mode is "test": only testers\' cars are locked, nobody else notices anything.', 'live': 'Mode is "live": it counts for everybody.',
               'off': 'Mode is "off": nothing is locked until you switch to test or live.'}[c['mode']])
    return bad


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------
COLORS = {'free': '#9aa3b2', 'basic': '#4cc2ff', 'elite': '#ff3b4e'}
BRAND = {'discord': '#5865f2', 'patreon': '#f1465a'}


def page(title, body, accent='#ff3b4e'):
    return f'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>{html.escape(title)} · MkElite</title><style>
*{{box-sizing:border-box;margin:0}}
body{{min-height:100vh;display:grid;place-items:center;padding:24px;background:#0b0c10;color:#eef0f4;font:16px/1.5 system-ui,"Segoe UI",sans-serif}}
main{{width:100%;max-width:440px;background:#14161d;border:1px solid #262a35;border-top:3px solid {accent};border-radius:14px;padding:32px 28px}}
.brand{{font-size:13px;color:#9aa3b2;margin-bottom:20px}}.brand b{{color:#eef0f4}}
h1{{font-size:24px;line-height:1.25;margin-bottom:10px}}p{{color:#b9c0cd;margin-bottom:16px}}p b{{color:#eef0f4}}
.code{{font-size:40px;font-weight:700;letter-spacing:.18em;font-variant-numeric:tabular-nums;margin:4px 0 14px}}
button,.b{{display:block;width:100%;padding:13px 16px;border:0;border-radius:9px;background:{accent};color:#fff;font-family:inherit;font-size:16px;font-weight:600;line-height:1.3;text-align:center;text-decoration:none;cursor:pointer;margin-top:10px}}
button:hover,.b:hover{{filter:brightness(1.12)}}button:focus-visible,.b:focus-visible{{outline:3px solid #fff;outline-offset:2px}}
.q{{background:#222631;text-align:left}}.tier{{display:inline-block;padding:5px 14px;border-radius:99px;font-weight:700;color:#0b0c10;margin-bottom:18px}}
small{{color:#8b93a3;display:block;margin-top:18px;font-size:13px}}</style></head><body><main>
<div class="brand"><b>MkElite</b> members</div>{body}</main></body></html>'''


def confirm_page(a):
    P = PROVIDER_NAMES[a['provider']]
    test = '<small>Test login: a pretend ' + P + ' page comes next. Nothing real is connected.</small>' if a['sim'] else \
        '<small>MkElite only sees your ' + P + ' name and ' + ('your roles in the MkElite server' if a['provider'] == 'discord' else 'your memberships') + '. Never your password.</small>'
    return page('Connect ' + P, f'''<h1>Connect {P} to your game</h1>
<p>For driver <b>{html.escape(a['name'] or a['player'])}</b>. Only go on if the game shows this same number:</p>
<div class="code">{a['code']}</div><form method="post" action="/go/{a['pub']}"><button>Continue with {P}</button></form>{test}''', BRAND[a['provider']])


def result_page(title, text, tier):
    chip = f'<div class="tier" style="background:{COLORS[tier]}">{TIER_NAMES[tier]}</div>' if tier else ''
    return page(title, f'{chip}<h1>{html.escape(title)}</h1><p style="margin:0">{html.escape(text)}</p>', COLORS[tier] if tier else '#6b7280')


def sim_page(provider, q):
    P = PROVIDER_NAMES[provider]
    keep = ''.join(f'<input type="hidden" name="{k}" value="{html.escape(q.get(k, ""))}">' for k in ('state', 'redirect_uri'))
    items = ''.join(f'<button class="q" name="case" value="{c}">{html.escape(t)}</button>' for c, t in SIM_CASES[provider])
    return page('Test ' + P, f'''<h1>Pretend {P}</h1><p>This stands in for the real {P} page. Who is logging in?</p>
<form method="post" action="/sim/{provider}/agree">{keep}{items}<button class="q" name="case" value="cancel">Cancel the login</button></form>
<small>Only testers can get here.</small>''', BRAND[provider])


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------
def make_handler(service):
    class Handler(BaseHTTPRequestHandler):
        server_version, sys_version, timeout = 'EliteMembers', '', 15

        def ip(self):
            ip = self.client_address[0]
            fwd = self.headers.get('X-Forwarded-For')
            return fwd.split(',')[-1].strip()[:45] if fwd and ip in ('127.0.0.1', '::1') else ip

        def send(self, code, body, kind, extra=()):
            body = body.encode()
            self.send_response(code)
            self.send_header('Content-Type', kind)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('X-Content-Type-Options', 'nosniff')
            if kind.startswith('text/html'):
                self.send_header('Content-Security-Policy', "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'")
            for k, v in extra:
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def json(self, code, obj):
            self.send(code, json.dumps(obj), 'application/json')

        def html(self, code, text, extra=()):
            self.send(code, text, 'text/html; charset=utf-8', extra)

        def gone(self):
            self.html(410, result_page('This login has expired', 'Start it again from the game.', None))

        def form(self):
            try:
                n = int(self.headers.get('Content-Length') or 0)
            except ValueError:
                return None
            return self.rfile.read(n) if 0 <= n <= 8192 else None

        def sim_query(self, provider, rest, form):
            self.json(*sim_answer(provider, rest, None, self.headers, form))

        def do_GET(self):
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            if u.path == '/online' and self.client_address[0] == '127.0.0.1' and not self.headers.get('X-Forwarded-For'):
                return self.json(200, service.guard.online() if service.guard else {'servers': 0, 'seats': []})
            if u.path == '/health':
                return self.json(200, {'ok': True, 'version': VERSION})
            m = re.match(r'^/sim/(discord|patreon)/(.+)$', u.path)
            if m and m.group(2) != 'authorize':                      # the service asking its own fake Discord / Patreon
                return self.sim_query(m.group(1), m.group(2), {})
            if not service.allowed(self.ip(), 'page', 60):
                return self.html(429, result_page('Too many tries', 'Wait a minute, then try again.', None))
            if m:
                a = service.by('oauth', q.get('state', ''))
                return self.html(200, sim_page(m.group(1), q)) if a and a['sim'] else self.gone()
            m = re.match(r'^/l/([\w-]+)$', u.path)
            if m:
                a = service.by('pub', m.group(1))
                return self.html(200, confirm_page(a)) if a and a['state'] == 'waiting' else self.gone()
            m = re.match(r'^/cb/(discord|patreon)$', u.path)
            if m:
                c = SimpleCookie()
                try:
                    c.load(self.headers.get('Cookie') or '')
                except Exception:
                    pass
                title, text, tier = service.finish(m.group(1), q, c['mkl'].value if 'mkl' in c else '')
                return self.html(200 if tier else 400, result_page(title, text, tier), [('Set-Cookie', 'mkl=; Path=/; Max-Age=0')])
            self.html(404, result_page('Nothing here', 'Start a login from the game.', None))

        def do_POST(self):
            raw, path = self.form(), urlparse(self.path).path
            if raw is None:
                return self.json(413, {'ok': False, 'error': 'too long'})
            m = re.match(r'^/go/([\w-]+)$', path)
            if m:
                to = service.go(m.group(1))
                if not to:
                    return self.gone()
                secure = '; Secure' if service.public().startswith('https') else ''
                return self.html(303, '', [('Location', to[0]), ('Set-Cookie', f'mkl={to[1]}; Path=/; Max-Age={ATTEMPT_S}; HttpOnly; SameSite=Lax{secure}')])
            m = re.match(r'^/sim/(discord|patreon)/(token|agree)$', path)
            if m:
                form = {k: v[0] for k, v in parse_qs(raw.decode('utf-8', 'replace')).items()}
                if m.group(2) == 'token':
                    return self.sim_query(m.group(1), 'token', form)
                a = service.by('oauth', form.get('state', ''))
                if not a or not a['sim']:
                    return self.gone()
                case, q = form.get('case'), {'state': form['state']}
                if case in dict(SIM_CASES[m.group(1)]):
                    q['code'] = 'sim-code-%s-%s' % (case, a['player'])
                else:
                    q['error'] = 'access_denied'
                return self.html(303, '', [('Location', service.public() + '/cb/%s?' % m.group(1) + urlencode(q))])
            routes = {'/hello': (service.hello, 120), '/start': (service.start, 12), '/poll': (service.poll, 120),
                      '/logout': (service.logout, 30), '/preview': (service.preview, 60)}
            if path not in routes:
                return self.json(404, {'ok': False, 'error': 'not found'})
            do, limit = routes[path]
            if not service.allowed(self.ip(), path, limit):
                return self.json(429, {'ok': False, 'error': 'too many tries, wait a minute'})
            try:
                d = json.loads(raw.decode('utf-8'))
            except ValueError:
                d = None
            if not isinstance(d, dict):
                return self.json(400, {'ok': False, 'error': 'bad request'})
            try:
                self.json(*do(d))
            except sqlite3.Error as e:
                log(f'{path}: {e}')
                self.json(500, {'ok': False, 'error': 'service trouble'})

        def log_message(self, *a):           # (the log lists logins; addresses and links stay out of it)
            pass

    return Handler


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        e = sys.exc_info()[1]
        if not isinstance(e, (ConnectionError, TimeoutError)):
            log(f'request failed: {type(e).__name__}: {e}')


def make_server(folder, host, port):
    srv = Server((host, port), BaseHTTPRequestHandler)
    service = Service(folder, srv.server_address[1])
    srv.RequestHandlerClass = make_handler(service)
    return srv, service


# ---------------------------------------------------------------------------
# Self test: a pretend game and a pretend browser go through every case against a copy of the service
# ---------------------------------------------------------------------------
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a):
        return None


class Browser:
    def __init__(self):
        self.cookie, self.open = '', urllib.request.build_opener(NoRedirect).open

    def go(self, url, form=None):
        req = urllib.request.Request(url, data=urlencode(form).encode() if form is not None else None)
        if self.cookie:
            req.add_header('Cookie', self.cookie)
        try:
            r = self.open(req, timeout=10)
        except urllib.error.HTTPError as e:
            r = e
        c = r.headers.get('Set-Cookie')
        if c:
            self.cookie = c.split(';')[0]
        return r.status, r.headers.get('Location'), r.read().decode()


def selftest():
    folder = tempfile.mkdtemp(prefix='elite-members-test-')
    good = bad = 0

    def check(name, ok):
        nonlocal good, bad
        good, bad = good + bool(ok), bad + (not ok)
        print(('  ok      ' if ok else '  FAILED  ') + name)
    srv, sv = make_server(folder, '127.0.0.1', 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = 'http://127.0.0.1:%d' % srv.server_address[1]
    skew = [0]
    sv.now = lambda: time.time() + skew[0]
    global log
    real_log, log = log, lambda m: None
    ME, OTHER = '76561190000000001', '76561190000000002'

    def ask(path, **d):
        sv.rate.clear()
        req = urllib.request.Request(base + path, data=json.dumps(d).encode(), headers={'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def login(provider, case, token='', player=ME, browser=None):
        s, a = ask('/start', player=player, name='Tester', provider=provider, sim=True, token=token)
        if s != 200:
            return a
        b = browser or Browser()
        b.go(a['url'])
        _, to, _ = b.go(base + '/go/' + a['url'].rsplit('/', 1)[1], {})
        q = {k: v[0] for k, v in parse_qs(urlparse(to).query).items()}
        b.go(to)
        _, back, _ = b.go(base + '/sim/%s/agree' % provider, {'state': q['state'], 'redirect_uri': q['redirect_uri'], 'case': case})
        b.go(back)
        return ask('/poll', attempt=a['attempt'])[1]

    def on(me):
        return [f['needs'] for f in me['features'] if f['on']]
    try:
        db = connect(folder)
        db.execute("INSERT INTO testers (name) VALUES ('Tester')")
        db.commit()
        print('Who can see it')
        check('a normal player gets nothing at all', ask('/hello', player=OTHER, name='Somebody')[1] == {'ok': True, 'show': False})
        check('and cannot start a login', ask('/start', player=OTHER, name='Somebody', provider='discord')[0] == 403)
        check('or a test login', ask('/start', player=OTHER, name='Somebody', provider='discord', sim=True)[0] == 403)
        h = ask('/hello', player=ME, name='Tester')[1]
        check('the tester sees it, as Free', h['show'] and h['tester'] and h['guest']['tier'] == 'free' and on(h['guest']) == ['free'])
        check('another Steam account with the tester\'s name does not', not ask('/hello', player=OTHER, name='Tester')[1]['show'])
        for provider in PROVIDERS:
            print(PROVIDER_NAMES[provider])
            for case, text in SIM_CASES[provider]:
                r, want = login(provider, case), SIM_EXPECT.get(case, 'free')
                n = {'free': 1, 'basic': 3, 'elite': 5}[want]
                check(f'{text}: {TIER_NAMES[want]}, {n} of 5 features', r['state'] == 'done' and r['me']['tier'] == want and len(on(r['me'])) == n)
            r = login(provider, 'cancel')
            check('Cancelled: nothing unlocked', r['state'] == 'failed' and 'token' not in r)
        print('Staying logged in')
        r = login('discord', 'basic')
        tok = r['token']
        check('next time in game: still Basic, no login needed', ask('/hello', player=ME, name='Tester', token=tok)[1]['me']['tier'] == 'basic')
        r = login('patreon', 'elite', tok)
        check('Patreon added to it: the better one counts (Elite)', r['me']['tier'] == 'elite' and len(r['me']['links']) == 2 and 'token' not in r)
        check('a copied login does not work for another player', 'me' not in ask('/hello', player=OTHER, name='Tester', token=tok)[1])
        # the role is taken away: seen at the next check
        db.execute("UPDATE links SET access='sim-access-norole-x', refresh='sim-refresh-norole-x' WHERE provider='discord'")
        db.execute("UPDATE links SET access='sim-access-former-x', refresh='sim-refresh-former-x' WHERE provider='patreon'")
        db.commit()
        check('subscription ends: stays until the next check', ask('/hello', player=ME, name='Tester', token=tok)[1]['me']['tier'] == 'elite')
        skew[0] += RECHECK_S + 60
        ask('/hello', player=ME, name='Tester', token=tok)
        for _ in range(50):
            time.sleep(0.1)
            t = ask('/hello', player=ME, name='Tester', token=tok)[1]['me']['tier']
            if t == 'free':
                break
        check('and is gone after it', t == 'free')
        # trouble at Discord / Patreon
        db.execute("UPDATE links SET tier='elite', note='Elite role' WHERE provider='discord'")
        db.commit()
        real_fetch = globals()['fetch']

        def down(*a, **k):
            raise Unreachable('test')
        globals()['fetch'] = down
        skew[0] += RECHECK_S + 60
        t = ask('/hello', player=ME, name='Tester', token=tok, force=True)[1]['me']['tier']
        check('Discord is down: nobody loses anything', t == 'elite')
        skew[0] += GRACE_S
        check('down for more than 3 days: Free until it answers again', ask('/hello', player=ME, name='Tester', token=tok, force=True)[1]['me']['tier'] == 'free')
        globals()['fetch'] = real_fetch
        db.execute("UPDATE links SET access='nonsense', refresh='nonsense' WHERE provider='discord'")
        db.commit()
        skew[0] += 60
        me = ask('/hello', player=ME, name='Tester', token=tok, force=True)[1]['me']
        check('access taken back in Discord: asks to log in again', me['links'][0]['note'] == 'please log in again' and me['tier'] == 'free')
        print('Safety')
        one = login('discord', 'elite')
        two = login('discord', 'elite')
        h1, h2 = (ask('/hello', player=ME, name='Tester', token=x['token'])[1] for x in (one, two))
        check('one Discord account counts for one login: the newest', h1.get('forget') and h2['me']['tier'] == 'elite')
        s, a = ask('/start', player=ME, name='Tester', provider='discord', sim=True)
        b, thief = Browser(), Browser()
        _, to, _ = b.go(base + '/go/' + a['url'].rsplit('/', 1)[1], {})
        st = parse_qs(urlparse(to).query)['state'][0]
        thief.go(base + '/cb/discord?' + urlencode({'state': st, 'code': 'sim-code-elite-x'}))
        check('a login link finished in another browser is refused', ask('/poll', attempt=a['attempt'])[1]['state'] == 'waiting')
        check('a made-up login is refused', thief.go(base + '/cb/discord?state=abc&code=sim-code-elite-x')[0] == 400)
        skew[0] += ATTEMPT_S + 1
        check('a login link stops working after 10 minutes', b.go(a['url'])[0] == 410 and ask('/poll', attempt=a['attempt'])[1]['state'] == 'expired')
        ask('/logout', token=two['token'])
        check('logging out works', 'me' not in ask('/hello', player=ME, name='Tester', token=two['token'])[1])
        print('Paid cars')
        chat, kicks = [], []

        class Wire:                                      # stands where the game server is
            def sendto(self, data, addr):
                chat.append(data[3:].decode('utf-32-le')) if data[0] == Guard.SEND_CHAT else kicks.append(data[1]) if data[0] == Guard.KICK else None

            def bind(self, a): pass
            def settimeout(self, a): pass
            def close(self): pass
        g = Guard.__new__(Guard)
        g.sv, g.now, g.sock, g.servers, g.kicked, g.lock, g.stop, g.beat = sv, sv.now, Wire(), {}, {}, threading.RLock(), False, 0
        wide = lambda t: bytes((len(t),)) + t.encode('utf-32-le')
        small = lambda t: bytes((len(t),)) + t.encode()
        A = ('127.0.0.1', 1)

        def sit(player, car, sid=1, name='Tester'):
            chat.clear(), kicks.clear(), g.servers.clear()
            g.packet(A, bytes((Guard.JOINED,)) + wide(name) + wide(player) + bytes((sid,)) + small(car) + small('skin'))
            g.packet(A, bytes((Guard.LOADED, sid)))
            g.tick()

        def wait(seconds, kmh=0, sid=1):
            for _ in range(int(seconds)):
                skew[0] += 1
                g.packet(A, bytes((Guard.UPDATE, sid)) + struct.pack('<6fBHf', 0, 0, 0, kmh / 3.6, 0, 0, 1, 900, 0))
                g.tick()
        NSX, HORSE = 'MKELITE_honda_nsx_StreetLegends', 'sayrx_mustang_darkhorse_blackedout'
        sit(ME, HORSE)
        wait(LOGIN_S - 5)
        check('parked without login: told, not kicked before the time is up', not kicks and any('Log in' in t for t in chat))
        wait(10)
        check('then kicked', kicks and kicks[0] == 1)
        sit(ME, HORSE)
        wait(AGAIN_S + 3)
        check('straight back in: shorter patience', bool(kicks))
        skew[0] += 1900
        sit(ME, HORSE)
        wait(10, 60)
        check('drives without the tier (lock switched off on his PC): kicked within seconds', bool(kicks))
        r = login('discord', 'basic')
        sit(ME, HORSE)
        wait(LOGIN_S + 5)
        check('Basic in an Elite car: kicked', bool(kicks))
        sit(ME, NSX)
        wait(30, 150)
        check('Basic in a Basic car: drives', not kicks and not chat)
        h = ask('/hello', player=ME, name='Tester')[1]
        check('recognised by the Steam ID without any login on this PC, names not told', h['me']['tier'] == 'basic' and h['me']['links'][0]['name'] == 'logged in')
        db.execute("UPDATE links SET access='sim-access-norole-x', refresh='sim-refresh-norole-x' WHERE provider='discord'")
        db.commit()
        wait(RECHECK_S - 40, 150)
        early = bool(kicks)
        wait(80, 150)
        for _ in range(30):
            time.sleep(0.05)
            wait(1, 150)
        wait(ENDED_S, 150)
        check('membership ends while driving: out within about 10 minutes, warned first', not early and kicks and any('no longer active' in t for t in chat))
        sit(OTHER, HORSE, 2, 'Somebody')
        wait(LOGIN_S + 5, 150, 2)
        check('test mode: other players are left alone', not kicks and not chat)
        ask('/logout', token=r['token'])
        print('Tester tools')
        r = ask('/preview', player=ME, name='Tester', tier='elite')[1]
        check('try a tier without logging in', r['me']['tier'] == 'elite' and r['me']['realTier'] == 'free')
        check('normal players cannot', ask('/preview', player=OTHER, name='Somebody', tier='elite')[0] == 403)
        c = sv.config.get()
        sv.config.save(dict(c, mode='off'))
        check('switched off: invisible for the tester too', ask('/hello', player=ME, name='Tester')[1] == {'ok': True, 'show': False})
        sv.config.save(dict(c, mode='live'))
        h = ask('/hello', player=OTHER, name='Somebody')[1]
        check('live: everybody sees it, but no test tools', h['show'] and not h['tester'] and ask('/start', player=OTHER, name='S', provider='discord', sim=True)[0] == 403)
        sit(OTHER, HORSE, 2, 'Somebody')
        wait(LOGIN_S + 5, 0, 2)
        check('live: everybody needs the tier', bool(kicks))
        sit(OTHER, 'gbe_real_street_supra', 2, 'Somebody')
        wait(LOGIN_S + 5, 150, 2)
        check('and free cars stay free', not kicks and not chat)
        db.close()
    finally:
        srv.shutdown()
        srv.server_close()
        log = real_log
        shutil.rmtree(folder, ignore_errors=True)
    print(f'\n{good} passed, {bad} failed' + ('' if bad else '. The login system works.'))
    return 1 if bad else 0


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------
def list_of(s):
    return [x.strip() for x in s.split(',') if x.strip()]


def say(prompt, old='', secret=False):
    shown = ' [keep]' if old and secret else f' [{old}]' if old else ''
    v = (getpass.getpass if secret else input)(f'{prompt}{shown}: ').strip()
    return v or old


def pick_patreon_tiers(p):
    """with the creator's token the tiers can be picked from a list"""
    token = say("Creator's Access Token (used once to list your tiers, not saved)", secret=True)
    if token:
        try:
            q = {'include': 'tiers', 'fields[tier]': 'title,amount_cents', 'fields[campaign]': 'vanity'}
            status, d = fetch('GET', REAL['patreon']['api'] + '/campaigns?' + urlencode(q), {'Authorization': 'Bearer ' + token})
        except Unreachable as e:
            status, d = 0, {'errors': str(e)}
        if status == 200 and d.get('data'):
            p['campaign_id'] = str(d['data'][0]['id'])
            tiers = sorted(((t.get('attributes') or {}).get('amount_cents') or 0, str((t.get('attributes') or {}).get('title') or '?'), str(t['id']))
                           for t in d.get('included') or [] if t.get('type') == 'tier')
            print(f"  Your campaign: {p['campaign_id']}")
            for i, (c, title, _) in enumerate(tiers, 1):
                print(f'  {i}. {title} ({c / 100:.2f})')
            for tier in ('basic', 'elite'):
                nums = [int(x) for x in list_of(say(f'Which numbers unlock {TIER_NAMES[tier]}? (for example 1,2)')) if x.isdigit()]
                p['tiers'][tier] = [tiers[n - 1][2] for n in nums if 1 <= n <= len(tiers)]
            return
        print(f'  Patreon did not accept that token ({status}).')
    p['campaign_id'] = say('Campaign ID', p['campaign_id'])
    for tier in ('basic', 'elite'):
        p['tiers'][tier] = list_of(say(f'Tier names or IDs that unlock {TIER_NAMES[tier]} (comma between)', ', '.join(p['tiers'][tier])))


def setup(config):
    c = config.get()
    url = (c['public_url'] or 'http://YOUR.IP:8096').rstrip('/')
    print('\nEnter keeps what is in the brackets. Test logins work without any of this.\n')
    if say('Set up Discord now? (y/n)', 'n').lower().startswith('y'):
        d = c['discord']
        print(f'\n  In https://discord.com/developers/applications: New Application, then OAuth2.\n  Add this redirect: {url}/cb/discord\n')
        d['client_id'] = say('Client ID', d['client_id'])
        d['client_secret'] = say('Client Secret (not shown while you paste)', d['client_secret'], True)
        d['guild_id'] = say('Discord server ID', d['guild_id'])
        for tier in ('basic', 'elite'):
            d['roles'][tier] = list_of(say(f'Role IDs that unlock {TIER_NAMES[tier]} (comma between)', ', '.join(d['roles'][tier])))
    if say('\nSet up Patreon now? (y/n)', 'n').lower().startswith('y'):
        p = c['patreon']
        print(f'\n  In https://www.patreon.com/portal/registration/register-clients: Create Client, API version 2.\n  Redirect URI: {url}/cb/patreon\n')
        p['client_id'] = say('Client ID', p['client_id'])
        p['client_secret'] = say('Client Secret (not shown while you paste)', p['client_secret'], True)
        pick_patreon_tiers(p)
    config.save(c)
    print('\nSaved.')
    return check_keys(config)


def check_keys(config):
    c, bad = config.get(), 0
    for p in PROVIDERS:
        k, P = c[p], PROVIDER_NAMES[p]
        if not (k['client_id'] and k['client_secret']):
            print(f'{P}: not set up yet (test logins work)')
            continue
        form = {'client_id': k['client_id'], 'client_secret': k['client_secret']}
        form.update({'grant_type': 'client_credentials', 'scope': 'identify'} if p == 'discord' else
                    {'grant_type': 'authorization_code', 'code': 'check', 'redirect_uri': c['public_url'] + '/cb/patreon'})
        try:
            status, d = fetch('POST', REAL[p]['token'], form=form)
            err = str(d.get('error') or '') if isinstance(d, dict) else ''
            ok = status == 200 if p == 'discord' else status == 400 and err == 'invalid_grant'     # (right keys, made-up code)
            print(f'{P}: ' + ('keys are right' if ok else f'keys not accepted ({status} {err})'))
            bad += not ok
        except Unreachable as e:
            print(f'{P}: could not be reached ({e})')
            bad += 1
        groups = k['roles'] if p == 'discord' else k['tiers']
        for miss in [n for n, v in (('server ID', k.get('guild_id', '-')), ('campaign ID', k.get('campaign_id', '-')), ('Basic', groups['basic']), ('Elite', groups['elite'])) if not v]:
            print(f'  still missing: {miss}')
            bad += 1
    return 1 if bad else 0


def main():
    ap = argparse.ArgumentParser(description='MkElite members: Discord / Patreon login and tiers')
    ap.add_argument('--dir', default=default_dir())
    sub = ap.add_subparsers(dest='cmd', required=True)
    s = sub.add_parser('serve')
    s.add_argument('--host', default='0.0.0.0')
    s.add_argument('--port', type=int, default=8096)
    for n in ('selftest', 'setup', 'check', 'status', 'players', 'features', 'cars'):
        sub.add_parser(n)
    s = sub.add_parser('car')
    s.add_argument('model')
    s.add_argument('needs', choices=TIERS)
    s = sub.add_parser('online')
    s.add_argument('--port', type=int, default=0)
    for n in ('protect', 'unprotect'):
        s = sub.add_parser(n)
        s.add_argument('folder', nargs='?')
        s.add_argument('--port', type=int, default=0)
    s = sub.add_parser('tester')
    s.add_argument('what', choices=('add', 'remove'))
    s.add_argument('who')
    s = sub.add_parser('logout')
    s.add_argument('who')
    s = sub.add_parser('mode')
    s.add_argument('mode', choices=('test', 'live', 'off'))
    s = sub.add_parser('url')
    s.add_argument('url')
    s = sub.add_parser('feature')
    s.add_argument('id')
    s.add_argument('needs', choices=TIERS + ('remove',))
    s.add_argument('name', nargs='?')
    a = ap.parse_args()
    if a.cmd == 'selftest':
        return selftest()
    config = Config(a.dir)
    if a.cmd == 'serve':
        srv, service = make_server(a.dir, a.host, a.port)
        try:
            threading.Thread(target=Guard(service, a.port).run, daemon=True).start()
        except OSError as e:
            log(f'guard: UDP port {a.port} is not free ({e}); paid cars are NOT protected')
        log(f"members service {VERSION} on port {a.port}, mode {service.config.get()['mode']}, address {service.public()}")
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        return 0
    if a.cmd == 'setup':
        return setup(config)
    if a.cmd == 'check':
        return check_keys(config)
    if a.cmd in ('protect', 'unprotect'):
        return protect_command(config, a)
    if a.cmd == 'online':
        port = a.port or urlparse(config.get()['public_url'] or 'http://x:8096').port or 8096
        try:
            with urllib.request.urlopen(f'http://127.0.0.1:{port}/online', timeout=5) as r:
                d = json.loads(r.read())
        except (OSError, ValueError) as e:
            print(f'The service does not answer: {e}')
            return 1
        print(f"{d['servers']} protected server(s) connected")
        for x in d['seats']:
            print(f"{x['name']:<24} {x['id']}  {x['car']} ({TIER_NAMES[x['needs']]}): " + ('allowed' if x['state'] == 'ok' else x['state'] + (f", kick in {x['left']} s" if x['left'] is not None else '')))
        return 0
    c, db = config.get(), connect(a.dir)
    if a.cmd == 'mode':
        config.save(dict(c, mode=a.mode))
        print({'test': 'Only testers see it.', 'live': 'Everybody on a server with the script sees it.', 'off': 'Nobody sees it.'}[a.mode])
        if a.mode == 'live':
            if not any(c[p]['client_id'] and c[p]['client_secret'] for p in PROVIDERS):
                print('WARNING: neither Discord nor Patreon is set up, so nobody can unlock a paid car. Run: sudo elite-members setup')
            print('Make sure "UseSteamAuth: true" is in extra_cfg.yml of the protected servers: then nobody can join under a subscriber\'s Steam ID.')
    elif a.cmd == 'url':
        if not re.match(r'^https?://[^/\s]+$', a.url.rstrip('/')):
            print('The address looks like http://1.2.3.4:8096')
            return 1
        config.save(dict(c, public_url=a.url.rstrip('/')))
        print('Address: ' + a.url.rstrip('/'))
    elif a.cmd == 'tester':
        who, sid = clean(a.who), bool(STEAM_RE.match(a.who))
        db.execute('DELETE FROM testers WHERE id=? OR lower(name)=lower(?)', (who, who))
        if a.what == 'add':
            db.execute('INSERT INTO testers (id, name) VALUES (?,?)', (who if sid else '', '' if sid else who))
        db.commit()
        print(f"{who}: {'is a tester' if a.what == 'add' else 'no longer a tester'}")
    elif a.cmd == 'feature':
        f = [x for x in c['features'] if x['id'] != a.id]
        old = [x for x in c['features'] if x['id'] == a.id]
        if a.needs != 'remove':
            f.append({'id': a.id, 'name': a.name or (old[0]['name'] if old else a.id), 'needs': a.needs})
        config.save(dict(c, features=f))
        a.cmd = 'features'
        c = config.get()
    elif a.cmd == 'logout':
        rows = db.execute('SELECT id, name FROM profiles WHERE player=? OR lower(name)=lower(?)', (a.who, a.who)).fetchall()
        for r in rows:
            db.execute('DELETE FROM links WHERE profile=?', (r['id'],))
            db.execute('DELETE FROM profiles WHERE id=?', (r['id'],))
        db.commit()
        print(f'{len(rows)} logged out')
    elif a.cmd == 'players':
        rows = db.execute('SELECT p.name, p.player, l.* , l.name AS account_name FROM links l JOIN profiles p ON p.id=l.profile ORDER BY p.seen DESC').fetchall()
        for r in rows:
            print(f"{r[0]:<24} {r['player']}  {r['provider']}{' (test)' if r['sim'] else ''}: {r['account_name']}, {TIER_NAMES[r['tier']]} ({r['note']})")
        print(f'{len(rows)} logins')
    elif a.cmd == 'status':
        print(f"Mode: {c['mode']}\nAddress: {c['public_url'] or 'not set'}")
        t = [f"{r['name'] or 'Steam'} ({r['id'] or 'not seen in game yet'})" for r in db.execute('SELECT * FROM testers')]
        print('Testers: ' + (', '.join(t) or 'nobody'))
        for p in PROVIDERS:
            k = c[p]
            print(f"{PROVIDER_NAMES[p]}: {'set up' if k['client_id'] and k['client_secret'] else 'not set up yet, test logins only'}   redirect: {c['public_url']}/cb/{p}")
    elif a.cmd in ('car', 'cars'):
        if a.cmd == 'car':
            cars = {k: v for k, v in c['cars'].items() if k.lower() != a.model.strip().lower()}
            config.save(dict(c, cars=dict(cars, **{a.model.strip().lower(): a.needs})))
        for m, t in sorted(config.get()['cars'].items(), key=lambda x: (-rank(x[1]), x[0])):
            print(f'{TIER_NAMES[t]:<6} {m}')
        print('Every other car is free. Changes count within a second, no restart needed.')
    if a.cmd == 'features':
        for x in sorted(c['features'], key=lambda x: rank(x['needs'])):
            print(f"{TIER_NAMES[x['needs']]:<6} {x['id']:<20} {x['name']}")
    db.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
