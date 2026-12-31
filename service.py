# -*- coding: utf-8 -*-
import os
import sys

import xbmc
import xbmcaddon
import xbmcvfs

sys.path.insert(0, os.path.join(xbmcvfs.translatePath(xbmcaddon.Addon().getAddonInfo('path')), 'resources', 'lib'))

from kviff_api import KviffApi  # noqa: E402
from playback import PlaybackSync  # noqa: E402
from store import SettingsStore  # noqa: E402


def log(msg):
    xbmc.log('[%s] %s' % (xbmcaddon.Addon().getAddonInfo('id'), msg), xbmc.LOGWARNING)


monitor = xbmc.Monitor()
player = PlaybackSync(KviffApi(SettingsStore()), log)
while not monitor.waitForAbort(5):
    player.tick()
player.finish()
