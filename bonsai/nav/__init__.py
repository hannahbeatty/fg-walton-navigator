"""Vessel navigation: sources (NMEA .dat logs, UHDAS bins, NMEA over UDP) feeding one NavStore."""
from __future__ import annotations

from .store import NavBatch, NavStore


def make_source(settings):
    if settings.nav_source == "uhdas":
        from .uhdas_source import UhdasNavSource
        return UhdasNavSource(settings.gbin_folder, settings.hbin_folder,
                              settings.gbin_columns, settings.hbin_columns)
    if settings.nav_source == "udp":
        from .udp_source import UdpNavSource
        return UdpNavSource(settings.udp_port, settings.udp_bind, settings.udp_record_folder,
                            settings.udp_max_rate_hz)
    from .dat_source import DatNavSource
    return DatNavSource(settings.dat_folder)


def make_store(settings) -> NavStore:
    return NavStore(make_source(settings), settings)


__all__ = ["NavBatch", "NavStore", "make_source", "make_store"]
