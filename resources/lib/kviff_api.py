# -*- coding: utf-8 -*-
"""Klient pro novou platformu KVIFF.TV (Tivio / Firebase).

Tento modul nezávisí na Kodi, aby šel testovat i mimo něj.
"""
import base64
import json
import random
import time
from concurrent.futures import ThreadPoolExecutor

import requests

API_KEY = 'AIzaSyB02udgMkNLADkLJ_w5YNBMR2VR1WHfusI'   # veřejný klíč webu kviff.tv
PROJECT = 'tivio-production'
ORG_ID = 't9MsEI24hFFMzEjOSrNB'                      # organizace KVIFF.TV
WEB = 'https://kviff.tv'
PAIR_URL = WEB + '/pair?code=%s'
FIRESTORE = 'https://firestore.googleapis.com/v1/projects/%s/databases/(default)/documents' % PROJECT
DOC_PREFIX = 'projects/%s/databases/(default)/documents/' % PROJECT
FUNCTIONS = 'https://europe-west3-%s.cloudfunctions.net/' % PROJECT
IDENTITY = 'https://identitytoolkit.googleapis.com/v1/accounts:'
SECURETOKEN = 'https://securetoken.googleapis.com/v1/token'

UA = ('Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 (KHTML, like Gecko) '
      'Chrome/124.0 Safari/537.36')

# Stejné schopnosti jako posílá oficiální aplikace pro Android.
CAPABILITIES = [
    {'codec': 'h264', 'protocol': 'dash', 'encryption': 'widevine'},
    {'codec': 'h264', 'protocol': 'dash', 'encryption': 'none'},
    {'codec': 'h264', 'protocol': 'hls', 'encryption': 'none'},
]

# Pole videí a štítků potřebná pro výpis; bez výběru polí jsou odpovědi mnohonásobně větší.
VIDEO_FIELDS = ('name', 'description', 'year', 'assets.cover', 'created', 'hide', 'seasonNumber', 'episodeNumber',
                'publishedStatus')
TAG_FIELDS = ('assets.tag_landscape_cover', 'tagTypeRef')
SERIES_TAG_TYPE = 'globalTagTypes/1X9nXUOc9XbtobIcFdyA'

# Štítky všech filmů a filmů v předplatném; filmy mimo předplatné vyžadují doplatek.
FILM_TAG = 'organizations/%s/tags/TEol5NCjOZfk6FRdj9A3' % ORG_ID
SUBSCRIPTION_TAG = 'organizations/%s/tags/uSsPzg9G1vi7jHlHsYOM' % ORG_ID

MIN_SYNC_DURATION = 10 * 60 * 1000  # kratší videa (trailery, spoty) se do historie neposílají

FILTER_OPS = {
    '==': 'EQUAL', '!=': 'NOT_EQUAL', '<': 'LESS_THAN', '<=': 'LESS_THAN_OR_EQUAL',
    '>': 'GREATER_THAN', '>=': 'GREATER_THAN_OR_EQUAL', 'in': 'IN', 'not-in': 'NOT_IN',
    'array-contains': 'ARRAY_CONTAINS', 'array-contains-any': 'ARRAY_CONTAINS_ANY',
}

# Řady s bannery opakují videa z ostatních řad.
SKIP_COMPONENTS = ('BANNER', 'HERO_BANNER', 'BACKGROUND', 'BACKGROUND_BLUR')

# Osobní řady a jejich zdroj v účtu: pole se záznamy a název odkazu v záznamu.
PERSONAL_ROWS = {'continueToWatch': ('watchPositions', 'videoRef'), 'favourites': ('favorites', 'contentRef')}

INVITE_LIFETIME = 300  # web generuje nový kód po 5 minutách


class ApiError(Exception):
    def __init__(self, message, status=None, body=None):
        Exception.__init__(self, message)
        self.status = status
        self.body = body


class NotLoggedIn(ApiError):
    pass


class PaymentRequired(ApiError):
    """Účet nemá video zaplacené ani v předplatném."""


def _short(text, n=600):
    text = text if isinstance(text, str) else repr(text)
    return text if len(text) <= n else text[:n] + '...'


# ---------------------------------------------------------------- Firestore --

def fs_decode(value):
    """Převede hodnotu Firestore REST API na obyčejný Python objekt."""
    if not isinstance(value, dict):
        return value
    if 'mapValue' in value:
        return {k: fs_decode(v) for k, v in value['mapValue'].get('fields', {}).items()}
    if 'arrayValue' in value:
        return [fs_decode(v) for v in value['arrayValue'].get('values', [])]
    for key in ('stringValue', 'booleanValue', 'doubleValue', 'timestampValue', 'referenceValue'):
        if key in value:
            v = value[key]
            if key == 'referenceValue' and v.startswith(DOC_PREFIX):
                v = v[len(DOC_PREFIX):]
            return v
    if 'integerValue' in value:
        return int(value['integerValue'])
    if 'nullValue' in value:
        return None
    return value


def fs_doc(doc):
    out = {k: fs_decode(v) for k, v in doc.get('fields', {}).items()}
    out['_path'] = doc.get('name', '')[len(DOC_PREFIX):] if doc.get('name', '').startswith(DOC_PREFIX) else doc.get('name')
    return out


def _ref(path):
    return {'referenceValue': DOC_PREFIX + path}


def _where(field, op, value):
    return {'fieldFilter': {'field': {'fieldPath': field}, 'op': op, 'value': value}}


# --------------------------------------------------------------------- API --

class KviffApi(object):
    """store: objekt s metodami get(key) a set(key, value) pro trvalé uložení tokenů.
    log: funkce log(msg) pro ladicí výpisy."""

    def __init__(self, store, log=None):
        self.store = store
        self.log = log or (lambda msg: None)
        self._user = None
        self.s = requests.Session()
        self.s.headers.update({'User-Agent': UA, 'Referer': WEB + '/', 'Origin': WEB})

    # ---- HTTP helper
    def _req(self, method, url, what, **kw):
        kw.setdefault('timeout', 20)
        try:
            r = self.s.request(method, url, **kw)
        except requests.RequestException as e:
            raise ApiError('%s: síťová chyba (%s)' % (what, e))
        self.log('%s %s -> %s %s' % (method, url.split('?')[0], r.status_code, _short(r.text, 300)))
        try:
            data = r.json()
        except ValueError:
            raise ApiError('%s: server nevrátil JSON (HTTP %s, %s)' % (what, r.status_code,
                           r.headers.get('content-type')), r.status_code, _short(r.text))
        if not r.ok:
            err = data.get('error') if isinstance(data, dict) else None
            msg = err.get('message') if isinstance(err, dict) else err
            raise ApiError('%s: HTTP %s %s' % (what, r.status_code, msg or ''), r.status_code, data)
        return data

    # ---- organizace / tenant
    def tenant_id(self):
        tid = self.store.get('tenant_id')
        if tid:
            return tid
        doc = self._req('GET', '%s/organizations/%s' % (FIRESTORE, ORG_ID), 'Načtení organizace',
                        params={'key': API_KEY, 'mask.fieldPaths': 'userManagement'})
        org = fs_doc(doc)
        tid = (org.get('userManagement') or {}).get('tenantId')
        if not tid:
            raise ApiError('V nastavení organizace KVIFF.TV chybí tenantId', body=doc)
        self.store.set('tenant_id', tid)
        return tid

    # ---- Firebase Auth
    def _save_auth(self, data):
        self.store.set('id_token', data.get('idToken') or data.get('id_token'))
        self.store.set('refresh_token', data.get('refreshToken') or data.get('refresh_token'))
        expires = int(data.get('expiresIn') or data.get('expires_in') or 3600)
        self.store.set('expires_at', str(int(time.time()) + expires - 120))
        uid = data.get('localId') or data.get('user_id')
        if uid:
            self.store.set('uid', uid)

    def is_logged_in(self):
        return bool(self.store.get('refresh_token')) and self.store.get('anonymous') != 'true'

    def logout(self):
        for k in ('id_token', 'refresh_token', 'expires_at', 'uid', 'anonymous', 'profile_id', 'profile_name', 'profile_kids'):
            self.store.set(k, '')

    def id_token(self, required=True):
        tok = self.store.get('id_token')
        exp = int(self.store.get('expires_at') or 0)
        if tok and exp > time.time():
            return tok
        rt = self.store.get('refresh_token')
        if not rt:
            if required:
                raise NotLoggedIn('Nejste přihlášeni')
            return None
        try:
            data = self._req('POST', SECURETOKEN, 'Obnovení přihlášení', params={'key': API_KEY},
                             data={'grant_type': 'refresh_token', 'refresh_token': rt})
        except ApiError as e:
            if e.status in (400, 401, 403):
                self.logout()
                raise NotLoggedIn('Přihlášení vypršelo, přihlaste se znovu')
            raise
        self._save_auth(data)
        return self.store.get('id_token')

    def sign_in_anonymous(self):
        """Dočasný anonymní uživatel (stejně jako web před přihlášením). Vrací jeho idToken."""
        res = self.call('signUpWithTenant', {'tenantId': self.tenant_id(), 'organizationId': ORG_ID,
                                             'isAnonymous': True}, auth=False, use_stored=False)
        token = res.get('token') or res.get('customToken') if isinstance(res, dict) else res
        if not isinstance(token, str):
            raise ApiError('signUpWithTenant nevrátil token', body=res)
        data = self._req('POST', IDENTITY + 'signInWithCustomToken', 'Anonymní přihlášení',
                         params={'key': API_KEY},
                         json={'token': token, 'returnSecureToken': True, 'tenantId': self.tenant_id()})
        return data['idToken']

    def sign_in_custom_token(self, token):
        data = self._req('POST', IDENTITY + 'signInWithCustomToken', 'Přihlášení tokenem',
                         params={'key': API_KEY},
                         json={'token': token, 'returnSecureToken': True, 'tenantId': self.tenant_id()})
        self._save_auth(data)
        self.store.set('anonymous', 'false')

    # ---- účet: osoby, historie a oblíbené
    def _user_path(self):
        payload = self.id_token().split('.')[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4)))
        return '/users/' + claims['tivioUserId']

    def _account(self):
        """Data přihlášeného účtu; načtou se jednou za běh doplňku."""
        if self._user is None:
            fields = ['profiles', 'watchPositions', 'watchHistory', 'favorites']
            self._user = fs_doc(self._req('GET', FIRESTORE + self._user_path(), 'Načtení účtu',
                                          params={'key': API_KEY, 'mask.fieldPaths': fields},
                                          headers={'Authorization': 'Bearer ' + self.id_token()}))
        return self._user

    def profiles(self):
        """Osoby přihlášeného účtu jako seznam {'id', 'name', 'kids'}."""
        return [{'id': p['id'], 'name': p.get('name') or '',
                 'kids': bool(((p.get('survey') or {}).get('age') or {}).get('kidsOnly'))}
                for p in self._account().get('profiles') or []]

    def _personal_paths(self, row_type):
        field, ref = PERSONAL_ROWS[row_type]
        profile_id = self.store.get('profile_id')
        paths = [x[ref] for x in self._account().get(field) or []
                 if not profile_id or x.get('profileId') == profile_id]
        return list(dict.fromkeys(paths))

    def watch_history(self):
        """Historie zvolené osoby: {cesta videa: {'position', 'duration', 'watched'}}, časy v sekundách."""
        profile_id = self.store.get('profile_id')
        if not profile_id or not self.is_logged_in():
            return {}
        history = {}
        for x in self._account().get('watchHistory') or []:
            position, duration = x.get('position') or 0, x.get('videoDuration') or 0
            if x.get('profileId') == profile_id and duration:
                # stejné pravidlo pro zhlédnuté video jako na webu
                watched = duration - position <= min(max(duration * 0.05, 10000), 300000)
                history[x['videoRef']] = {'position': position / 1000.0, 'duration': duration / 1000.0,
                                          'watched': watched}
        return history

    def watch_payload(self, video_id):
        """Neměnná část záznamu do historie, nebo None pro krátká videa, která se neposílají."""
        path = 'videos/' + video_id
        video = fs_doc(self._req('GET', '%s/%s' % (FIRESTORE, path), 'Údaje o videu',
                                 params={'key': API_KEY, 'mask.fieldPaths': ['profiles', 'tags', 'episodeNumber',
                                                                             'seasonNumber']}))
        duration = next((p['duration'] for p in (video.get('profiles') or {}).values() if p.get('duration')), 0)
        if duration < MIN_SYNC_DURATION:
            return None
        payload = {'videoPath': path, 'videoDuration': int(duration)}
        if video.get('episodeNumber'):
            payload['episodeNumber'] = video['episodeNumber']
            if video.get('seasonNumber'):
                payload['seasonNumber'] = video['seasonNumber']
            tags = self._documents(video.get('tags') or [])
            series = next((t for t, doc in tags.items() if doc.get('tagTypeRef') == SERIES_TAG_TYPE), None)
            if series:
                payload['tagPath'] = series
        return payload

    def save_position(self, payload, position, profile_id):
        """Uloží pozici (v milisekundách) do historie osoby; dokoukané video server vyřadí z rozkoukaných."""
        self.call('addWatchPosition', dict(payload, position=min(position, payload['videoDuration']),
                                           profileId=profile_id))

    def set_profile(self, profile):
        self.store.set('profile_id', profile['id'])
        self.store.set('profile_name', profile['name'])
        self.store.set('profile_kids', 'true' if profile['kids'] else 'false')

    def is_kids_profile(self):
        return self.store.get('profile_kids') == 'true'

    # ---- párování TV kódem (kviff.tv/pair)
    def create_invite(self):
        """Vytvoří pozvánku s 8místným kódem. Vrací dict s code, doc_id a token pro čtení."""
        try:
            anon = self.sign_in_anonymous()
        except ApiError as e:
            self.log('Anonymní přihlášení selhalo, zkouším bez něj: %s' % e)
            anon = None
        code = ''.join(random.choice('0123456789') for _ in range(8))
        body = {'fields': {
            'code': {'stringValue': code},
            'created': {'timestampValue': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())},
            'organizationRef': _ref('organizations/' + ORG_ID),
            'state': {'stringValue': 'NEW'},
            'type': {'stringValue': 'SINGLE_SIGN_ON'},
        }}
        headers = {'Authorization': 'Bearer ' + anon} if anon else {}
        doc = self._req('POST', FIRESTORE + '/invites', 'Vytvoření přihlašovacího kódu',
                        params={'key': API_KEY}, json=body, headers=headers)
        return {'code': code, 'doc_id': doc['name'].rsplit('/', 1)[-1], 'auth': anon,
                'created': time.time()}

    def poll_invite(self, invite):
        """Vrací True po úspěšném přihlášení, False když se ještě čeká."""
        headers = {'Authorization': 'Bearer ' + invite['auth']} if invite.get('auth') else {}
        doc = fs_doc(self._req('GET', '%s/invites/%s' % (FIRESTORE, invite['doc_id']), 'Kontrola kódu',
                               params={'key': API_KEY}, headers=headers))
        payload = doc.get('payload') or {}
        if payload.get('token'):
            self.sign_in_custom_token(payload['token'])
            self.close_invite(invite, 'CLOSED')
            return True
        if doc.get('state') in ('CANCELLED', 'EXPIRED'):
            raise ApiError('Kód byl zrušen nebo vypršel')
        return False

    def close_invite(self, invite, state='CANCELLED'):
        headers = {'Authorization': 'Bearer ' + invite['auth']} if invite.get('auth') else {}
        try:
            self._req('PATCH', '%s/invites/%s' % (FIRESTORE, invite['doc_id']), 'Zrušení kódu',
                      params={'key': API_KEY, 'updateMask.fieldPaths': ['state', 'payload']},
                      json={'fields': {'state': {'stringValue': state}, 'payload': {'nullValue': None}}},
                      headers=headers)
        except ApiError as e:
            self.log('Zrušení pozvánky selhalo: %s' % e)

    # ---- Cloud Functions (httpsCallable)
    def call(self, name, data, auth=True, use_stored=True):
        headers = {'Content-Type': 'application/json'}
        tok = self.id_token(required=auth) if use_stored else None
        if tok:
            headers['Authorization'] = 'Bearer ' + tok
        res = self._req('POST', FUNCTIONS + name, name, data=json.dumps({'data': data}), headers=headers)
        if isinstance(res, dict) and 'error' in res:
            raise ApiError('%s: %s' % (name, res['error'].get('message')), body=res)
        return res.get('result') if isinstance(res, dict) else res

    def get_source(self, video_id):
        try:
            return self.call('getSourceUrl', {
                'id': video_id,
                'documentType': 'video',
                'capabilities': CAPABILITIES,
            })
        except ApiError as e:
            error = e.body.get('error') if isinstance(e.body, dict) else None
            if isinstance(error, dict) and (error.get('details') or {}).get('reason') == 'MONETIZATION':
                raise PaymentRequired('Video není zaplacené', e.status, e.body)
            raise

    # ---- filmy s doplatkem
    def extra_paid(self):
        """Filmy mimo předplatné: {cesta videa: True, pokud je má účet zaplacené}."""
        with ThreadPoolExecutor(2) as pool:
            films, subscription = pool.map(self._tag_paths, (FILM_TAG, SUBSCRIPTION_TAG))
        purchased = self._purchased() if self.is_logged_in() else set()
        return {path: path in purchased for path in films - subscription}

    def _tag_paths(self, tag_path):
        docs = self._query('Seznam filmů', 'videos', self._tag_where(tag_path), fields=('__name__',))
        return {fs_doc(d)['_path'] for d in docs}

    def _purchased(self):
        paid = {'arrayValue': {'values': [{'stringValue': 'PAID'}, {'stringValue': 'CANCELLING'}]}}
        docs = self._query('Nákupy', 'purchases', [_where('status', 'IN', paid)], fields=('videoRef', 'expired'),
                           parent=self._user_path(), headers={'Authorization': 'Bearer ' + self.id_token()})
        now = time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime())
        return {p['videoRef'] for p in map(fs_doc, docs)
                if p.get('videoRef') and (not p.get('expired') or p['expired'] > now)}

    # ---- katalog (Firestore, bez přihlášení)
    def menu(self):
        """Obrazovky hlavního menu jako seznam {'id', 'path', 'name', 'kids', 'adults'}."""
        docs = self._req('GET', '%s/organizations/%s/applications' % (FIRESTORE, ORG_ID), 'Načtení menu',
                         params={'key': API_KEY}).get('documents', [])
        # seznam pro web a pro ostatní aplikace se liší, dočasné obrazovky bývají jen v jednom z nich
        apps = sorted(map(fs_doc, docs), key=lambda a: a.get('type') != 'TIVIO_PRO')
        screens = {}
        for app in apps:
            for s in sorted(app.get('applicationScreens') or [], key=lambda s: s.get('order') or 0):
                if s.get('isHiddenFromMenu') or not s.get('screenRef'):
                    continue
                screen_id = s['screenRef'].rsplit('/', 1)[-1]
                show = s.get('showForUserProfileType') or {}
                screens.setdefault(screen_id, {'id': screen_id, 'path': s.get('path'), 'name': s.get('name'),
                                               'kids': show.get('kids', True), 'adults': show.get('adults', True)})
        return list(screens.values())

    def screen_rows(self, screen_id):
        """Řady obrazovky podle pořadí. Vynechává bannery a bez přihlášení i osobní řady."""
        where = [_where('screenRef', 'EQUAL', _ref('organizations/%s/screens/%s' % (ORG_ID, screen_id)))]
        rows = [fs_doc(d) for d in self._query('Řady obrazovky', 'rows', where,
                                               parent='/organizations/' + ORG_ID)]
        types = ('custom', 'filter', 'topWatched')
        if self.is_logged_in():
            types += tuple(PERSONAL_ROWS)
        rows = [r for r in rows if r.get('type') in types
                and r.get('itemComponent') not in SKIP_COMPONENTS]
        return sorted(rows, key=lambda r: r.get('order') or 0)

    def row_items(self, row_id):
        """Videa a štítky jedné řady."""
        doc = self._req('GET', '%s/organizations/%s/rows/%s' % (FIRESTORE, ORG_ID, row_id), 'Načtení řady',
                        params={'key': API_KEY})
        row = fs_doc(doc)
        if row.get('type') == 'filter':
            # hodnoty podmínek se předávají v původním tvaru, protože nesou typ
            conditions = doc['fields']['filter']['mapValue']['fields']['where']['arrayValue'].get('values', [])
            where = []
            for c in conditions:
                f = c['mapValue']['fields']
                where.append(_where(f['fieldPath']['stringValue'], FILTER_OPS[f['opStr']['stringValue']], f['value']))
            return self._videos(where, row['filter'].get('orderBy'))
        personal = row.get('type') in PERSONAL_ROWS
        if personal:
            paths = self._personal_paths(row['type'])
        elif row.get('type') == 'topWatched':
            data = {'organizationId': ORG_ID, 'rowId': row['rowId'], 'offset': 0, 'limit': 50,
                    'organizationLanguage': 'cs'}
            paths = [t['path'].lstrip('/') for t in self.call('getTilesInRow', data, auth=False)['items']]
        else:
            paths = [i['itemRef'] for i in row.get('customItems') or [] if i.get('itemRef')]
        docs = self._documents(paths)
        if personal:
            # v účtu bývají i trailery, které nejsou v katalogu
            docs = {p: d for p, d in docs.items()
                    if not p.startswith('videos/') or d.get('publishedStatus') == 'PUBLISHED'}
        return [docs[p] for p in paths if p in docs and not docs[p].get('hide')]

    def tag_videos(self, tag_path):
        """Publikovaná videa štítku od nejnovějších, díly seriálů podle série a dílu."""
        videos = self._videos(self._tag_where(tag_path))
        videos.sort(key=lambda v: v.get('created') or '', reverse=True)
        if videos and all(v.get('episodeNumber') for v in videos):
            videos.sort(key=lambda v: (v.get('seasonNumber') or 0, v['episodeNumber']))
        return videos

    @staticmethod
    def _tag_where(tag_path):
        return [
            _where('organizationRef', 'EQUAL', _ref('organizations/' + ORG_ID)),
            _where('publishedStatus', 'EQUAL', {'stringValue': 'PUBLISHED'}),
            _where('tags', 'ARRAY_CONTAINS', _ref(tag_path)),
        ]

    def _videos(self, where, order_by=None):
        docs = self._query('Seznam videí', 'videos', where, order_by, VIDEO_FIELDS)
        return [v for v in map(fs_doc, docs) if not v.get('hide')]

    def _query(self, what, collection, where, order_by=None, fields=None, parent='', headers=None):
        q = {'from': [{'collectionId': collection}],
             'where': {'compositeFilter': {'op': 'AND', 'filters': where}}}
        if order_by:
            q['orderBy'] = [{'field': {'fieldPath': order_by['fieldPath']},
                             'direction': 'DESCENDING' if order_by.get('directionStr') == 'desc' else 'ASCENDING'}]
        if fields:
            q['select'] = {'fields': [{'fieldPath': f} for f in fields]}
        rows = self._req('POST', FIRESTORE + parent + ':runQuery', what, params={'key': API_KEY},
                         json={'structuredQuery': q}, headers=headers)
        return [r['document'] for r in rows if 'document' in r]

    def _documents(self, paths):
        """Dokumenty podle cest. Nepřístupné a neexistující ve výsledku chybí."""
        if not paths:
            return {}
        try:
            rows = self._req('POST', FIRESTORE + ':batchGet', 'Načtení položek', params={'key': API_KEY},
                             json={'documents': [DOC_PREFIX + p for p in paths],
                                   'mask': {'fieldPaths': list(VIDEO_FIELDS + TAG_FIELDS)}})
        except ApiError as e:
            if e.status != 403:
                raise
            if len(paths) == 1:
                self.log('Nepřístupná položka: %s' % paths[0])
                return {}
            # jediná nepřístupná položka zablokuje celý dotaz, proto se dělí na poloviny
            half = len(paths) // 2
            res = self._documents(paths[:half])
            res.update(self._documents(paths[half:]))
            return res
        return {d['_path']: d for d in (fs_doc(r['found']) for r in rows if 'found' in r)}
