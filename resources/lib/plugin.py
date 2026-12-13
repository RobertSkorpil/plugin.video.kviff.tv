# -*- coding: utf-8 -*-
import os
import re
import time
import traceback
from urllib.parse import quote, urlencode

import routing
import xbmc
import xbmcaddon
import xbmcgui
import xbmcplugin
import xbmcvfs

from kviff_api import KviffApi, ApiError, NotLoggedIn, PAIR_URL, INVITE_LIFETIME

addon = xbmcaddon.Addon()
ADDON_ID = addon.getAddonInfo('id')
PROFILE = xbmcvfs.translatePath(addon.getAddonInfo('profile'))
ICON = addon.getAddonInfo('icon')
MEDIA = os.path.join(xbmcvfs.translatePath(addon.getAddonInfo('path')), 'resources', 'media')
plugin = routing.Plugin()

SKIP_COMPONENTS = ('BANNER', 'HERO_BANNER', 'BACKGROUND_BLUR')
DEFAULT_MENU = [('Filmy', '/screens/filmy'), ('Kolekce', '/screens/kolekce'),
                ('Děti', '/screens/deti'), ('Videa', '/screens/videa')]


def log(msg, level=xbmc.LOGINFO):
    xbmc.log('[%s] %s' % (ADDON_ID, msg), level)


def debug(msg):
    if addon.getSettingBool('debug'):
        log(msg)


class SettingsStore(object):
    def get(self, key):
        return addon.getSetting(key)

    def set(self, key, value):
        addon.setSetting(key, value or '')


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


def video_id_from_tile(tile):
    if tile.get('startupVideoId'):
        return tile['startupVideoId']
    m = re.search(r'/videos/([A-Za-z0-9]{20})/', tile.get('image') or '')
    return m.group(1) if m else None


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


def video_item(title, video_id=None, slug=None, image=None, plot='', year=None, duration=None):
    li = xbmcgui.ListItem(title)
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
    if duration:
        tag.setDuration(int(duration))
    if video_id:
        url = plugin.url_for(play, video_id)
    else:
        url = plugin.url_for(play_slug, slug=slug)
    return (url, li, False)


def tile_item(tile):
    href = tile.get('href') or ''
    title = tile.get('title') or ''
    image = tile.get('image')
    plot = strip_html(tile.get('description'))
    if href.startswith('/videos/'):
        return video_item(title, video_id_from_tile(tile), href.split('/', 2)[2], image, plot, tile.get('year'))
    if href.startswith('/tags/'):
        return folder(title, plugin.url_for(tag, href.split('/')[2]), image, plot)
    if href.startswith('/screens/'):
        return folder(title, plugin.url_for(screen, path=href), image, plot)
    if href.startswith('/series/'):
        return folder(title, plugin.url_for(page_tiles, path=href), image, plot)
    debug('Neznámý typ dlaždice: %s' % href)
    return None


def tile_items(tiles):
    """Položky z dlaždic; chybějící popis a rok videí doplní z Firestore (web je v některých řádcích neposílá)."""
    missing = {}
    for t in tiles:
        if (t.get('href') or '').startswith('/videos/') and not t.get('description'):
            vid = video_id_from_tile(t)
            if vid:
                missing[vid] = t
    if missing:
        for vid, info in api.videos_info(list(missing)).items():
            missing[vid]['description'] = tr(info.get('description'))
            missing[vid]['year'] = info.get('year')
    return [tile_item(t) for t in tiles]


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
    items.append(folder('Domů', plugin.url_for(screen, path='/')))
    menu = DEFAULT_MENU
    try:
        nav = (api.page('/').get('publicScreen') or {}).get('navigation') or []
        nav = [(n['title'], n['href']) for n in nav if n.get('href', '').startswith('/screens/')
               and n['href'] != '/screens/info']
        menu = nav or DEFAULT_MENU
    except Exception as e:
        log('Menu z webu se nepodařilo načíst: %s' % e, xbmc.LOGWARNING)
    for title, href in menu:
        items.append(folder(title, plugin.url_for(screen, path=href)))
    if api.is_logged_in():
        items.append(folder('Odhlásit se', plugin.url_for(logout)))
    add_items(items, content='files')


@plugin.route('/screen')
def screen():
    path = plugin.args.get('path', ['/'])[0]
    try:
        ps = api.page(path).get('publicScreen') or {}
    except Exception as e:
        return fail_dir(e)
    rows = [r for r in ps.get('rows', []) if r.get('tiles')
            and r.get('itemComponent') not in SKIP_COMPONENTS and (r.get('title') or r.get('name'))]
    if len(rows) <= 1:
        tiles = rows[0]['tiles'] if rows else [t for r in ps.get('rows', []) for t in r.get('tiles', [])]
        return add_items(tile_items(tiles))
    items = [folder(r.get('title') or r.get('name'),
                    plugin.url_for(row, path=path, row_id=r['id'])) for r in rows]
    add_items(items, content='files')


@plugin.route('/row')
def row():
    path = plugin.args['path'][0]
    row_id = plugin.args['row_id'][0]
    try:
        ps = api.page(path).get('publicScreen') or {}
    except Exception as e:
        return fail_dir(e)
    tiles = next((r.get('tiles', []) for r in ps.get('rows', []) if r.get('id') == row_id), [])
    add_items(tile_items(tiles))


@plugin.route('/page')
def page_tiles():
    path = plugin.args['path'][0]
    try:
        data = api.page(path)
    except Exception as e:
        return fail_dir(e)
    ent = data.get('publicEntity') or data.get('publicScreen') or {}
    tiles = ent.get('tiles') or [t for r in ent.get('rows', []) for t in r.get('tiles', [])]
    add_items(tile_items(tiles))


@plugin.route('/tag/<tag_id>')
def tag(tag_id):
    videos = api.tag_videos(tag_id) if api.is_logged_in() else None
    if videos:
        items = []
        for v in videos:
            vid = v['_path'].rsplit('/', 1)[-1]
            title = tr(v.get('name')) or vid
            items.append(video_item(title, vid, image='https://assets.tivio.studio/videos/%s/cover?scale=@1' % vid,
                                    plot=strip_html(tr(v.get('description')))))
        items.sort(key=lambda i: i[1].getLabel())
        return add_items(items)
    try:
        ent = api.page('/tags/' + tag_id).get('publicEntity') or {}
    except Exception as e:
        return fail_dir(e)
    add_items(tile_items(ent.get('tiles', [])))


@plugin.route('/login')
def login():
    do_login()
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
    except ApiError as e:
        report(e, 'Video se nepodařilo spustit')
        return xbmcplugin.setResolvedUrl(plugin.handle, False, xbmcgui.ListItem())
    log('Zdroj videa %s: %s' % (video_id, {k: v for k, v in src.items() if k != 'drm'}))
    url = src.get('url')
    if not url:
        report(ApiError('Server nevrátil adresu streamu', body=src), 'Video se nepodařilo spustit')
        return xbmcplugin.setResolvedUrl(plugin.handle, False, xbmcgui.ListItem())
    xbmcplugin.setResolvedUrl(plugin.handle, True, build_play_item(url, src.get('drm')))


@plugin.route('/play_slug')
def play_slug():
    slug = plugin.args['slug'][0]
    try:
        vid = (api.page('/videos/' + quote(slug)).get('publicVideo') or {}).get('id')
    except Exception as e:
        vid = None
        log('Nepodařilo se zjistit ID videa %s: %s' % (slug, e), xbmc.LOGERROR)
    if not vid:
        notify('Video nenalezeno')
        return xbmcplugin.setResolvedUrl(plugin.handle, False, xbmcgui.ListItem())
    play(vid)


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
    else:
        api.close_invite(invite)
    return ok


def run():
    try:
        plugin.run()
    except Exception as e:
        report(e, 'Neočekávaná chyba doplňku')
