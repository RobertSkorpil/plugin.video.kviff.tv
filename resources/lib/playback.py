# -*- coding: utf-8 -*-
"""Odesílání pozice přehrávání do historie KVIFF.TV.

Doplněk po spuštění videa končí, proto přehrávání sleduje služba. Údaje o videu jí předává
přes vlastnost hlavního okna Kodi."""
import json
import time

import xbmc
import xbmcgui

PROPERTY = 'plugin.video.kviff.tv.playback'
HOME_WINDOW = 10000
SAVE_INTERVAL = 180


def announce(url, video_id, profile_id):
    """Oznámí službě video, které se právě spouští."""
    xbmcgui.Window(HOME_WINDOW).setProperty(PROPERTY, json.dumps(
        {'url': url, 'video_id': video_id, 'profile_id': profile_id}))


class PlaybackSync(xbmc.Player):
    def __init__(self, api, log):
        xbmc.Player.__init__(self)
        self.api = api
        self.log = log
        self.video = None
        self.payload = None
        self.position = None
        self.changed = False
        self.saved_at = 0

    def onAVStarted(self):
        self.finish()
        window = xbmcgui.Window(HOME_WINDOW)
        data = window.getProperty(PROPERTY)
        if not data:
            return
        window.clearProperty(PROPERTY)
        video = json.loads(data)
        if video['url'] != self.getPlayingFile():
            return
        try:
            self.payload = self.api.watch_payload(video['video_id'])
        except Exception as e:
            self.log('Údaje pro historii se nepodařilo načíst: %s' % e)
            return
        if self.payload:
            self.video = video
            self.saved_at = time.time()

    def onPlayBackPaused(self):
        self.changed = True

    def onPlayBackSeek(self, seek_time, offset):
        self.changed = True

    def onPlayBackStopped(self):
        self.finish()

    def onPlayBackError(self):
        self.finish()

    def onPlayBackEnded(self):
        if self.video:
            self.position = self.payload['videoDuration']
        self.finish()

    def tick(self):
        """Volá se pravidelně; po zastavení už Kodi pozici nevrací, proto se průběžně pamatuje."""
        if not self.video or not self.isPlayingVideo():
            return
        self.position = int(self.getTime() * 1000)
        if self.changed or time.time() - self.saved_at >= SAVE_INTERVAL:
            self.save()

    def finish(self):
        if self.video and self.position is not None:
            self.save()
        self.video = self.payload = self.position = None
        self.changed = False

    def save(self):
        self.changed = False
        self.saved_at = time.time()
        try:
            self.api.save_position(self.payload, self.position, self.video['profile_id'])
        except Exception as e:
            self.log('Pozici se nepodařilo uložit: %s' % e)
