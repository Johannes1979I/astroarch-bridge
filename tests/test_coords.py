"""Precessione J2000 <-> JNow usata per EQUATORIAL_EOD_COORD."""
from astropy.time import Time

from astroarch_bridge.coords import j2000_to_jnow, jnow_to_j2000


def test_j2000_identita_a_j2000():
    ra, dec = j2000_to_jnow(5.5, 30.0, Time("J2000"))
    assert abs(ra - 5.5) < 1e-7 and abs(dec - 30.0) < 1e-6


def test_precessione_m39_2026():
    # M39 J2000 21h31m48s +48°26' -> a fine 2026 la RA cresce di ~1,5 min
    t = Time("2026-12-07T20:00:00", scale="utc")
    ra, dec = j2000_to_jnow(21.53, 48.4333, t)
    assert 0.020 < ra - 21.53 < 0.030          # ~1,3-1,8 minuti di RA
    assert 0.05 < dec - 48.4333 < 0.20          # ~0,1° in Dec


def test_andata_e_ritorno():
    t = Time("2026-12-07T20:00:00", scale="utc")
    for ra0, dec0 in [(0.1, 89.0), (5.38, 33.4), (12.0, -60.0), (23.9, 0.0)]:
        ra, dec = j2000_to_jnow(ra0, dec0, t)
        rb, db = jnow_to_j2000(ra, dec, t)
        assert abs(((rb - ra0 + 12) % 24) - 12) < 1e-6 and abs(db - dec0) < 1e-5
