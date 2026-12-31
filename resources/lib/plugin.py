# -*- coding: utf-8 -*-
import os
import re
import time
import traceback
from urllib.parse import urlencode

import routing
import xbmc
import xbmcaddon
import xbmcgui
import xbmcplugin
import xbmcvfs

from kviff_api import KviffApi, ApiError, NotLoggedIn, PaymentRequired, PAIR_URL, INVITE_LIFETIME
from playback import announce
from store import SettingsStore

addon = xbmcaddon.Addon()
ADDON_ID = addon.getAddonInfo('id')
PROFILE = xbmcvfs.translatePath(addon.getAddonInfo('profile'))
ICON = addon.getAddonInfo('icon')
MEDIA = os.path.join(xbmcvfs.translatePath(addon.getAddonInfo('path')), 'resources', 'media')
plugin = routing.Plugin()

# Obrazovky a řada žánrů ve Firestore; menu se použije, když se nepodaří načíst aktuální
DEFAULT_MENU = [
    {'id': 'HE1znP9jIej3f07IOtu2', 'path': 'home', 'name': 'Domů', 'kids': False, 'adults': True},
    {'id': '3il3aXxjEG7ChiXr9ZE4', 'path': 'filmy', 'name': 'Filmy', 'kids': False, 'adults': True},
    {'id': 'kfmhehpkhPZ8K4M7mYIc', 'path': 'kolekce', 'name': 'Kolekce', 'kids': False, 'adults': True},
    {'id': 'Z8I8YiopsxOGteK4PVhp', 'path': 'deti', 'name': 'Děti', 'kids': True, 'adults': True},
    {'id': 'auDGBUTh1K5rNyUZmapM', 'path': 'videa', 'name': 'Videa', 'kids': False, 'adults': True},
]
GENRES_ROW = 'I74n5R9Tqzi8yEpLe8id'


def log(msg, level=xbmc.LOGINFO):
    xbmc.log('[%s] %s' % (ADDON_ID, msg), level)


def debug(msg):
    if addon.getSettingBool('debug'):
        log(msg)


api = KviffApi(SettingsStore(), log=debug)


def notify(msg, error=True):
    xbmcgui.Dialog().notification('KVIFF.TV', msg,
                                  xbmcgui.NOTIFICATION_ERROR if error else xbmcgui.NOTIFICATION_INFO, 6000)


def report(e, title='Chyba'):
    log('%s: %s\n%s' % (title, e, traceback.format_exc()), xbmc.LOGERROR)
    if getattr(e, 'body', None):
        log('Odpověď serveru: %s' % (e.body,), xbmc.LOGERROR)
    xbmcgui.Dialog().ok('KVIFF.TV', '%s\n\n%s' % (title, e))


def strip_html(text):
    return re.sub(r'<[^>]+>', '', text or '').strip()


def tr(value):
    """Firestore překladové pole {cs:..., en:...} -> text."""
    if isinstance(value, dict):
        return value.get('cs') or value.get('en') or next(iter(value.values()), '')
    return value or ''


# ------------------------------------------------------------------ položky --

def folder(label, url, image=None, plot=''):
    li = xbmcgui.ListItem(label)
    if image:
        li.setArt({'thumb': image, 'poster': image, 'fanart': image, 'landscape': image})
    else:
        li.setArt({'icon': ICON, 'thumb': ICON})
    if plot:
        li.getVideoInfoTag().setPlot(plot)
    return (url, li, True)


def video_item(title, video_id, image=None, plot='', year=None, watch=None, paid=None):
    """paid: None u videí bez doplatku, jinak zda je doplatek zaplacený."""
    label = title
    if paid is not None:
        note = 'zaplaceno' if paid else 'doplatek'
        label = '%s [COLOR gold](%s)[/COLOR]' % (title, note)
        plot = '[B]%s[/B]\n%s' % ('Zaplaceno' if paid else 'Mimo předplatné, vyžaduje doplatek na kviff.tv', plot)
    li = xbmcgui.ListItem(label)
    li.setProperty('IsPlayable', 'true')
    if image:
        li.setArt({'thumb': image, 'poster': image, 'fanart': image, 'landscape': image})
    tag = li.getVideoInfoTag()
    tag.setTitle(title)
    tag.setMediaType('movie')
    if plot:
        tag.setPlot(plot)
    if year:
        try:
            tag.setYear(int(year))
        except (TypeError, ValueError):
            pass
    if watch and watch['watched']:
        tag.setPlaycount(1)
    elif watch:
        tag.setResumePoint(watch['position'], watch['duration'])
    return (plugin.url_for(play, video_id), li, False)


def cover(doc, kind):
    scales = (doc.get('assets') or {}).get(kind) or {}
    return (scales.get('@2') or scales.get('@1') or {}).get('background')


def doc_item(doc, history, extra_paid):
    """Položka z dokumentu Firestore: video, nebo složka štítku (kolekce, seriál, žánr)."""
    path = doc['_path']
    title = tr(doc.get('name'))
    plot = strip_html(tr(doc.get('description')))
    if path.startswith('videos/'):
        return video_item(title, path.split('/')[1], cover(doc, 'cover'), plot, doc.get('year'),
                          history.get(path), extra_paid.get(path))
    return folder(title, plugin.url_for(tag, ref=path), cover(doc, 'tag_landscape_cover'), plot)


def doc_items(docs):
    history, extra_paid = {}, {}
    if any(d['_path'].startswith('videos/') for d in docs):
        try:
            history = api.watch_history()
        except Exception as e:
            log('Historii se nepodařilo načíst: %s' % e, xbmc.LOGWARNING)
        try:
            extra_paid = api.extra_paid()
        except Exception as e:
            log('Filmy s doplatkem se nepodařilo načíst: %s' % e, xbmc.LOGWARNING)
    return [doc_item(d, history, extra_paid) for d in docs]


def add_items(items, content='movies'):
    items = [i for i in items if i]
    xbmcplugin.setContent(plugin.handle, content)
    xbmcplugin.addDirectoryItems(plugin.handle, items, len(items))
    xbmcplugin.endOfDirectory(plugin.handle)


def fail_dir(e, title='Načtení seznamu selhalo'):
    report(e, title)
    xbmcplugin.endOfDirectory(plugin.handle, succeeded=False)


# ------------------------------------------------------------------- trasy --

@plugin.route('/')
def root():
    items = []
    if not api.is_logged_in():
        items.append(folder('[B]Přihlásit se[/B]', plugin.url_for(login)))
    try:
        menu = api.menu() or DEFAULT_MENU
    except Exception as e:
        log('Menu se nepodařilo načíst: %s' % e, xbmc.LOGWARNING)
        menu = DEFAULT_MENU
    audience = 'kids' if api.is_kids_profile() else 'adults'
    for s in menu:
        if not s[audience] or s['path'] == 'info':
            continue
        title = 'Domů' if s['path'] == 'home' else tr(s['name'])
        route = films if s['path'] == 'filmy' else screen
        items.append(folder(title, plugin.url_for(route, s['id'])))
    if api.is_logged_in():
        name = api.store.get('profile_name')
        items.append(folder('Kdo se dívá: %s' % name if name else 'Kdo se dívá?', plugin.url_for(profile)))
        items.append(folder('Odhlásit se', plugin.url_for(logout)))
    add_items(items, content='files')


@plugin.route('/films/<screen_id>')
def films(screen_id):
    try:
        items = [folder(tr(r.get('name')), plugin.url_for(row, r['_path'].rsplit('/', 1)[-1]))
                 for r in api.screen_rows(screen_id)]
        items += doc_items(api.row_items(GENRES_ROW))
    except Exception as e:
        return fail_dir(e)
    add_items(items, content='files')


@plugin.route('/screen/<screen_id>')
def screen(screen_id):
    try:
        rows = api.screen_rows(screen_id)
    except Exception as e:
        return fail_dir(e)
    add_items([folder(tr(r.get('name')), plugin.url_for(row, r['_path'].rsplit('/', 1)[-1])) for r in rows],
              content='files')


@plugin.route('/row/<row_id>')
def row(row_id):
    try:
        docs = api.row_items(row_id)
    except Exception as e:
        return fail_dir(e)
    add_items(doc_items(docs))


@plugin.route('/tag')
def tag():
    try:
        docs = api.tag_videos(plugin.args['ref'][0])
    except Exception as e:
        return fail_dir(e)
    add_items(doc_items(docs))


@plugin.route('/login')
def login():
    do_login()
    xbmcplugin.endOfDirectory(plugin.handle, succeeded=False)
    xbmc.executebuiltin('Container.Update(%s,replace)' % plugin.url_for(root))


@plugin.route('/profile')
def profile():
    choose_profile()
    xbmcplugin.endOfDirectory(plugin.handle, succeeded=False)
    xbmc.executebuiltin('Container.Update(%s,replace)' % plugin.url_for(root))


@plugin.route('/logout')
def logout():
    api.logout()
    notify('Odhlášeno', error=False)
    xbmcplugin.endOfDirectory(plugin.handle, succeeded=False)
    xbmc.executebuiltin('Container.Update(%s,replace)' % plugin.url_for(root))


@plugin.route('/play/<video_id>')
def play(video_id):
    if not api.is_logged_in():
        if not do_login():
            return xbmcplugin.setResolvedUrl(plugin.handle, False, xbmcgui.ListItem())
    try:
        src = api.get_source(video_id) or {}
    except NotLoggedIn as e:
        notify(str(e))
        return xbmcplugin.setResolvedUrl(plugin.handle, False, xbmcgui.ListItem())
    except PaymentRequired:
        xbmcgui.Dialog().ok('KVIFF.TV', 'Tento film je potřeba zaplatit.\n\n'
                                        'Proveďte platbu na počítači na webu kviff.tv a potom film spusťte znovu.')
        return xbmcplugin.setResolvedUrl(plugin.handle, False, xbmcgui.ListItem())
    except ApiError as e:
        report(e, 'Video se nepodařilo spustit')
        return xbmcplugin.setResolvedUrl(plugin.handle, False, xbmcgui.ListItem())
    log('Zdroj videa %s: %s' % (video_id, {k: v for k, v in src.items() if k != 'drm'}))
    url = src.get('url')
    if not url:
        report(ApiError('Server nevrátil adresu streamu', body=src), 'Video se nepodařilo spustit')
        return xbmcplugin.setResolvedUrl(plugin.handle, False, xbmcgui.ListItem())
    profile_id = api.store.get('profile_id')
    if profile_id:
        announce(url, video_id, profile_id)
    xbmcplugin.setResolvedUrl(plugin.handle, True, build_play_item(url, src.get('drm')))


def build_play_item(url, drm):
    li = xbmcgui.ListItem(path=url)
    lower = url.lower().split('?')[0]
    if lower.endswith('.mp4') and not drm:
        return li
    proto = 'hls' if '.m3u8' in lower else 'mpd'
    li.setProperty('inputstream', 'inputstream.adaptive')
    li.setMimeType('application/vnd.apple.mpegurl' if proto == 'hls' else 'application/dash+xml')
    li.setContentLookup(False)
    li.setProperty('inputstream.adaptive.stream_headers',
                   urlencode({'User-Agent': api.s.headers['User-Agent'], 'Referer': 'https://kviff.tv/'}))
    enc = (drm or {}).get('encryption') if isinstance(drm, dict) else None
    if drm and enc and enc != 'none':
        log('DRM: %s, licence %s' % (enc, drm.get('licenseUrl')))
        import inputstreamhelper
        if not inputstreamhelper.Helper(proto, drm='com.widevine.alpha').check_inputstream():
            notify('Chybí Widevine (InputStream Helper)')
        headers = {'Content-Type': 'application/octet-stream'}
        headers.update(drm.get('licenseRequestHeaders') or {})
        li.setProperty('inputstream.adaptive.license_type', 'com.widevine.alpha')
        li.setProperty('inputstream.adaptive.license_key',
                       '%s|%s|R{SSM}|' % (drm['licenseUrl'], urlencode(headers)))
    return li


# --------------------------------------------------------------- přihlášení --

class PairWindow(xbmcgui.WindowDialog):
    def __init__(self, code, qr_path):
        w, h = 1280, 720
        self.closed = False
        self.addControl(xbmcgui.ControlImage(0, 0, w, h, os.path.join(MEDIA, 'bg.png')))
        size = 400
        if qr_path:
            self.addControl(xbmcgui.ControlImage(60, 140, size + 40, size + 40, os.path.join(MEDIA, 'white.png')))
            self.addControl(xbmcgui.ControlImage(80, 160, size, size, qr_path))
        x = 540 if qr_path else 120
        self.addControl(xbmcgui.ControlLabel(x, 140, 700, 50, '[B]Přihlášení ke KVIFF.TV[/B]', font='font30'))
        self.addControl(xbmcgui.ControlLabel(
            x, 220, 700, 300,
            '1. Naskenujte QR kód telefonem,\n    nebo otevřete [B]kviff.tv/pair[/B]\n'
            '2. Přihlaste se svým účtem\n3. Zadejte kód:', font='font13'))
        self.addControl(xbmcgui.ControlLabel(x, 430, 700, 80, '[B]%s-%s[/B]' % (code[:4], code[4:]),
                                             font='font30'))
        self.addControl(xbmcgui.ControlLabel(x, 560, 700, 40, 'Zavřít: Zpět', font='font12'))

    def onAction(self, action):
        if action.getId() in (xbmcgui.ACTION_PREVIOUS_MENU, xbmcgui.ACTION_NAV_BACK, xbmcgui.ACTION_STOP):
            self.closed = True
            self.close()


def make_qr(url):
    try:
        import qrcode
        if not xbmcvfs.exists(PROFILE):
            xbmcvfs.mkdirs(PROFILE)
        path = os.path.join(PROFILE, 'pair_qr.png')
        qr = qrcode.QRCode(box_size=10, border=2)
        qr.add_data(url)
        qr.make(fit=True)
        try:
            img = qr.make_image()
        except Exception:
            from qrcode.image.pure import PyPNGImage
            img = qr.make_image(image_factory=PyPNGImage)
        with open(path, 'wb') as f:
            img.save(f)
        return path
    except Exception as e:
        log('QR kód se nepodařilo vytvořit: %s' % e, xbmc.LOGWARNING)
        return None


def choose_profile():
    """Výběr osoby, podle které se řídí osobní řady a menu. Volba platí jen v doplňku."""
    try:
        profiles = api.profiles()
    except Exception as e:
        return report(e, 'Nepodařilo se načíst osoby')
    if not profiles:
        return notify('Účet nemá žádné osoby', error=False)
    index = 0
    if len(profiles) > 1:
        ids = [p['id'] for p in profiles]
        current = api.store.get('profile_id')
        index = xbmcgui.Dialog().select('Kdo se dívá?', [p['name'] for p in profiles],
                                        preselect=ids.index(current) if current in ids else -1)
    if index >= 0:
        api.set_profile(profiles[index])


def do_login():
    xbmcgui.Dialog().ok('KVIFF.TV', 'Sledování vyžaduje předplatné KVIFF.TV. Na další obrazovce se zobrazí kód '
                                    'a QR kód. Otevřete na telefonu nebo počítači kviff.tv/pair, přihlaste se '
                                    'a zadejte kód.')
    try:
        invite = api.create_invite()
    except ApiError as e:
        report(e, 'Nepodařilo se získat přihlašovací kód')
        return False
    log('Přihlašovací kód vytvořen (dokument %s)' % invite['doc_id'])
    win = PairWindow(invite['code'], make_qr(PAIR_URL % invite['code']))
    win.show()
    monitor = xbmc.Monitor()
    ok = False
    try:
        while not win.closed and not monitor.abortRequested():
            if monitor.waitForAbort(2):
                break
            try:
                if api.poll_invite(invite):
                    ok = True
                    break
            except ApiError as e:
                log('Kontrola kódu: %s' % e, xbmc.LOGWARNING)
                if e.status in (401, 403, 404) or 'zrušen' in str(e):
                    report(e, 'Přihlášení se nezdařilo')
                    break
            if time.time() - invite['created'] > INVITE_LIFETIME:
                notify('Kód vypršel, zkuste to znovu')
                break
    finally:
        win.close()
        del win
    if ok:
        notify('Přihlášení proběhlo úspěšně', error=False)
        choose_profile()
    else:
        api.close_invite(invite)
    return ok


def run():
    try:
        plugin.run()
    except Exception as e:
        report(e, 'Neočekávaná chyba doplňku')
