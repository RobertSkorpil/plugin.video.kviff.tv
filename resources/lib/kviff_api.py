# -*- coding: utf-8 -*-
"""Klient pro novou platformu KVIFF.TV (Tivio / Firebase).

Tento modul nezávisí na Kodi, aby šel testovat i mimo něj.
"""
import json
import random
import re
import time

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

INVITE_LIFETIME = 300  # web generuje nový kód po 5 minutách


class ApiError(Exception):
    def __init__(self, message, status=None, body=None):
        Exception.__init__(self, message)
        self.status = status
        self.body = body


class NotLoggedIn(ApiError):
    pass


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


# --------------------------------------------------------------------- API --

class KviffApi(object):
    """store: objekt s metodami get(key) a set(key, value) pro trvalé uložení tokenů.
    log: funkce log(msg) pro ladicí výpisy."""

    def __init__(self, store, log=None):
        self.store = store
        self.log = log or (lambda msg: None)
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
        for k in ('id_token', 'refresh_token', 'expires_at', 'uid', 'anonymous'):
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
        return self.call('getSourceUrl', {
            'id': video_id,
            'documentType': 'video',
            'capabilities': CAPABILITIES,
        })

    # ---- katalog z veřejných stránek kviff.tv
    def page(self, path):
        try:
            r = self.s.get(WEB + path, timeout=20)
        except requests.RequestException as e:
            raise ApiError('Stránka %s: síťová chyba (%s)' % (path, e))
        if not r.ok:
            raise ApiError('Stránka %s: HTTP %s' % (path, r.status_code), r.status_code)
        m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', r.text, re.S)
        if not m:
            raise ApiError('Stránka %s nemá očekávaný formát' % path)
        props = json.loads(m.group(1)).get('props', {}).get('pageProps', {})
        return props.get('serverProps', props)

    def videos_info(self, video_ids, fields=('description', 'year')):
        """Vybraná pole videí podle ID jedním dotazem (bez přihlášení). Při chybě vrací prázdný dict."""
        if not video_ids:
            return {}
        try:
            rows = self._req('POST', FIRESTORE + ':batchGet', 'Údaje o videích', params={'key': API_KEY},
                             json={'documents': [DOC_PREFIX + 'videos/' + vid for vid in video_ids],
                                   'mask': {'fieldPaths': list(fields)}})
        except ApiError as e:
            self.log('Načtení údajů o videích selhalo: %s' % e)
            return {}
        docs = (fs_doc(r['found']) for r in rows if 'found' in r)
        return {d['_path'].rsplit('/', 1)[-1]: d for d in docs}

    def tag_videos(self, tag_id, limit=300):
        """Všechna publikovaná videa daného štítku (vyžaduje přihlášení). Při chybě vrací None."""
        try:
            tok = self.id_token(required=False)
        except ApiError:
            tok = None
        headers = {'Authorization': 'Bearer ' + tok} if tok else {}
        # štítky bývají uložené buď pod organizací, nebo globálně
        for tag_path in ('organizations/%s/tags/%s' % (ORG_ID, tag_id), 'tags/' + tag_id):
            res = self._tag_query(tag_path, headers, limit)
            if res:
                return res
        return None

    def _tag_query(self, tag_path, headers, limit):
        try:
            q = {'structuredQuery': {
                'from': [{'collectionId': 'videos'}],
                'where': {'compositeFilter': {'op': 'AND', 'filters': [
                    {'fieldFilter': {'field': {'fieldPath': 'organizationRef'}, 'op': 'EQUAL',
                                     'value': _ref('organizations/' + ORG_ID)}},
                    {'fieldFilter': {'field': {'fieldPath': 'tags'}, 'op': 'ARRAY_CONTAINS',
                                     'value': _ref(tag_path)}},
                    {'fieldFilter': {'field': {'fieldPath': 'publishedStatus'}, 'op': 'EQUAL',
                                     'value': {'stringValue': 'PUBLISHED'}}},
                ]}},
                'limit': limit,
            }}
            rows = self._req('POST', FIRESTORE + ':runQuery', 'Seznam videí štítku',
                             params={'key': API_KEY}, json=q, headers=headers)
            return [fs_doc(r['document']) for r in rows if 'document' in r]
        except Exception as e:  # záložní cesta je výpis z webu
            self.log('Firestore dotaz na štítek selhal: %s' % e)
            return None
