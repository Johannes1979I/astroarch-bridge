"""Conversione di epoca delle coordinate equatoriali.

Le montature INDI ricevono `EQUATORIAL_EOD_COORD`, cioè coordinate
all'equinozio di data (JNow). SIMBAD/Sesame (`SkyCoord.from_name`) e il
plate solving (WCS di astrometry.net) restituiscono invece coordinate
ICRS/J2000. Fra le due c'è la precessione: nel 2026 circa 0,36° in RA,
abbastanza da mettere un oggetto fuori campo in un Newton a 1200 mm.
"""
from __future__ import annotations


def j2000_to_jnow(ra_hours: float, dec_deg: float, when=None) -> tuple[float, float]:
    """RA (ore) / Dec (gradi) J2000 → equinozio di data (JNow).

    `when` è un astropy Time (default: adesso).
    """
    import astropy.units as u
    from astropy.coordinates import FK5, SkyCoord
    from astropy.time import Time

    t = when if when is not None else Time.now()
    sc = SkyCoord(ra=ra_hours * u.hourangle, dec=dec_deg * u.deg, frame=FK5(equinox="J2000"))
    n = sc.transform_to(FK5(equinox=t))
    return float(n.ra.hour), float(n.dec.deg)


def jnow_to_j2000(ra_hours: float, dec_deg: float, when=None) -> tuple[float, float]:
    """RA (ore) / Dec (gradi) all'equinozio di data → J2000."""
    import astropy.units as u
    from astropy.coordinates import FK5, SkyCoord
    from astropy.time import Time

    t = when if when is not None else Time.now()
    sc = SkyCoord(ra=ra_hours * u.hourangle, dec=dec_deg * u.deg, frame=FK5(equinox=t))
    n = sc.transform_to(FK5(equinox="J2000"))
    return float(n.ra.hour), float(n.dec.deg)
