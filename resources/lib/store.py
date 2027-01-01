# -*- coding: utf-8 -*-
import xbmcaddon


class SettingsStore(object):
    """Trvalé hodnoty v nastavení doplňku. Sdílí je doplněk a služba, proto se pokaždé čtou aktuální."""

    def get(self, key):
        return xbmcaddon.Addon().getSetting(key)

    def set(self, key, value):
        xbmcaddon.Addon().setSetting(key, value or '')
