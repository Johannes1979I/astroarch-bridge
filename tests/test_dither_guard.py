"""Prove di dither_guard con Ekos finto e un vero server TCP che imita PHD2."""
import asyncio, json, os
import astroarch_bridge.dither_guard as dg

class Ekos:
    def __init__(s, guide=15, cap=9, guider=1): s.guide, s.cap, s.guider, s.down = guide, cap, guider, False
    async def q(s, *a, **k):
        if s.down: return -1, "x"
        if a[2].endswith("getOption"):
            return 0, str({"GuiderType": s.guider, "DitherPixels": 5.0, "DitherThreshold": 5.0, "DitherSettle": 30, "DitherTimeout": 90}[a[3]])
        return 0, str(s.guide if "/Guide" in a[1] else s.cap)

class Phd2:
    def __init__(s): s.app, s.settling, s.cal, s.unlocks, s.calls = "Guiding", False, True, True, []
    async def handle(s, r, w):
        w.write(b'{"Event":"Version","id":1}\r\nrobaccia\r\n')
        while (l := await r.readline()):
            m = json.loads(l); k = m["method"]; res = 0
            if k == "get_app_state": res = s.app
            elif k == "get_settling": res = s.settling
            elif k == "get_calibrated": res = s.cal
            else:
                s.calls.append((k, m.get("params")))
                if k == "dither" and not s.cal:
                    w.write(json.dumps({"id": 1, "error": {"code": 1, "message": "Dither error"}}).encode() + b"\n"); continue
                if s.unlocks: s.ekos.guide = 12
            w.write(json.dumps({"id": 1, "result": res}).encode() + b"\n")

async def run(n, ekos, phd, hook=None):
    phd.ekos = ekos; dg._qdbus = ekos.q; out = []; notes = []
    async def alert(d): notes.append(d['title'])
    clock = [1000.0]
    class T: 
        @staticmethod
        def monotonic(): return clock[0]
    dg.time = T
    srv = await asyncio.start_server(phd.handle, "127.0.0.1", 0)
    os.environ["ASTROARCH_PHD2_PORT"] = str(srv.sockets[0].getsockname()[1])
    g = dg.DitherGuard(alert)
    for i in range(n):
        if hook: hook(i, ekos, phd)
        out.append(await g.step()); clock[0] += 5
    srv.close(); return out, phd.calls, notes

def go(*a, **k): return asyncio.run(run(*a, **k))

def test_sblocco_con_dither():
    o, c, n = go(8, Ekos(), Phd2())
    assert c == [("dither", {"amount": 5.0, "raOnly": False, "settle": {"pixels": 5.0, "time": 30, "timeout": 90}})], (o, c)
    assert o.index("dither") == 4 and o[-1] == "ok" and n == ["Dither sbloccato"], (o, n)
def test_dither_normale_non_toccato():
    p = Phd2(); p.settling = True
    o, c, n = go(40, Ekos(), p); assert not c and not n
def test_stabilizzazione_a_tratti():
    def h(i, e, p): p.settling = i % 4 == 0
    o, c, n = go(40, Ekos(), Phd2(), h); assert not c
def test_posa_in_corso_mai_dither():
    o, c, n = go(8, Ekos(cap=2), Phd2()); assert [k for k, _ in c] == ["guide"] and c[0][1]["recalibrate"] is False
def test_non_calibrato():
    p = Phd2(); p.cal = False
    o, c, n = go(8, Ekos(), p); assert [k for k, _ in c] == ["guide"] and "PHD2 SENZA CALIBRAZIONE" in n
def test_guida_ferma():
    for a in ("Stopped", "Looping", "Calibrating", "Paused", "LostLock"):
        p = Phd2(); p.app = a
        assert not go(20, Ekos(), p)[1], a
def test_guider_interno():
    assert not go(20, Ekos(guider=0), Phd2())[1]
def test_ekos_fuori_dithering():
    assert not go(20, Ekos(guide=12), Phd2())[1]
def test_ekos_chiuso():
    e = Ekos(); e.down = True
    assert not go(20, e, Phd2())[1]
def test_si_arrende_dopo_due():
    p = Phd2(); p.unlocks = False
    o, c, n = go(60, Ekos(), p); assert len(c) == 2 and n.count("DITHER BLOCCATO") == 1, (c, n)
def test_secondo_blocco_stessa_notte():
    def h(i, e, p):
        if i == 15: e.guide = 15
    o, c, n = go(30, Ekos(), Phd2(), h); assert len(c) == 2
def test_phd2_assente():
    async def f():
        dg._qdbus = Ekos().q; os.environ["ASTROARCH_PHD2_PORT"] = "1"
        try: await dg.DitherGuard(None).step(); return False
        except OSError: return True
    assert asyncio.run(f())

if __name__ == "__main__":
    for k, v in list(globals().items()):
        if k.startswith("test_"): v(); print("OK", k)
