"""Away, preparing and home for the Frame TVs (the hub's occupancy hooks).

Away: Frame's photos come off every TV (nobody finds them in a TV's Art menu
while the lodge is empty), the TV goes to standby and, if it has one, its
outlet (a Home Assistant switch, set on the TVs page) is turned off. A TV
Frame can't reach that still holds Frame's photos gets its outlet turned back
on until they are cleared.

Preparing and home are the same for Frame: outlets back on, photos back up,
and each TV left on or in standby as it was before the lodge went away.

The hook only records the request; the worker does the work and keeps at it
until every TV is there. A different stay starting while away brings Frame
home by itself (someone arrived without anyone saying so).
"""
import logging
import re
import time

from django.db import transaction
from django.utils import timezone

from bdh_sdk import occupancy as occ

from . import discovery, power, service, sync, tv as tvlib
from .models import TV, Occupancy, Placement

log = logging.getLogger(__name__)

LABEL = "TV photos"
#: How often the worker looks while TVs are still being cleared or readied.
WORK_INTERVAL = 15
#: Unfinished work is reported as partial after this long (it is still retried).
AWAY_PARTIAL = 10 * 60
HOME_PARTIAL = 60 * 60
#: A TV whose outlet Frame turned on gets this long to come up before it counts as stuck.
BOOT_WAIT = 5 * 60
#: How often an unreachable TV is sent a Wake-on-LAN.
WAKE_EVERY = 5 * 60
SOCKET_RE = re.compile(r"^switch\.[a-z0-9_]+$")

_DONE, _WORKING, _STUCK = "done", "working", "stuck"

_problems = {}  # tv id -> (why it isn't there yet, stuck)
_woke = {}  # tv id -> time.monotonic() of the last Wake-on-LAN
_first_woke = {}  # tv id -> time.monotonic() of the first Wake-on-LAN for this request
_socket_on = {}  # tv id -> time.monotonic() Frame turned its outlet on
_powered = set()  # tv ids Frame turned on to get them home (they go back to standby after)


def row():
    return Occupancy.objects.get_or_create(id=1)[0]


def new_tv_gen():
    """``occ_gen`` for a TV just found: nothing to do unless the lodge is away."""
    o = Occupancy.objects.filter(id=1).first()
    return o.gen if o is not None and o.state != occ.AWAY else 0


def going_away():
    """True while the lodge is away (Frame keeps photos off the TVs)."""
    return Occupancy.objects.filter(id=1, state=occ.AWAY).exists()


def interval():
    """Seconds until the worker should look again, or None for its usual pace."""
    return WORK_INTERVAL if Occupancy.objects.filter(id=1, phase=occ.WORKING).exists() else None


# --- the hooks -------------------------------------------------------------------------

def request(state, request_id, arrival=None):
    """The hub's ``occupancy`` hook: record it, the worker does the rest."""
    occ.check_request(state, request_id)
    if _set(state, request_id, occ.parse_arrival(arrival)):
        service.wake_worker()


def status():
    """The hub's ``occupancy_status`` hook, from Frame's records."""
    o = Occupancy.objects.filter(id=1).first()
    if o is None:
        return occ.OccupancyStatus()
    phase = o.phase if o.phase in occ.PHASES else occ.WORKING
    return occ.OccupancyStatus(state=o.state, phase=phase, request_id=o.request_id,
                               detail=o.detail, updated=o.updated)


def _stay_key():
    seen = service.last_seen
    if seen is None:
        return "?"  # the hub hasn't said yet
    return seen[0].key[:64] if seen[0] is not None else ""


def _set(state, request_id, arrival=None):
    """Make ``state`` Frame's target. False if this request was already taken."""
    now = timezone.now()
    with transaction.atomic():
        row()
        o = Occupancy.objects.select_for_update().get(id=1)
        if o.request_id == request_id:
            return False
        flip = (state == occ.AWAY) != (o.state == occ.AWAY)
        o.state, o.request_id, o.arrival, o.updated = state, request_id, arrival, now
        if flip:
            o.gen += 1
            o.since = now
            o.phase, o.detail = occ.WORKING, "Starting"
            if state == occ.AWAY:
                # occ_power is kept: it is only cleared once a TV is home again, so a
                # TV still on its way home keeps what it was before the last away.
                o.away_at, o.away_stay_key = now, _stay_key()
        o.save()
    log.info("Occupancy: %s (%s)%s", state, request_id, "" if flip else "; nothing new for the TVs")
    if flip:
        _problems.clear()
        _first_woke.clear()
        _powered.clear()
    refresh(now)
    return True


# --- the worker's part -------------------------------------------------------------------

def _tvs():
    return [t for t in TV.objects.all() if not t.host.startswith(discovery.MOVED)]


def work(active=None):
    """Do what's left for the current target; called by the worker every pass."""
    o = row()
    if _auto_home(o):
        o = row()
    skip = discovery.skipped()
    for t in _tvs():
        if t.occ_gen == o.gen:
            continue
        if Occupancy.objects.filter(id=1).values_list("gen", flat=True).first() != o.gen:
            return  # asked something else meanwhile; the next pass does that
        use = discovery.enabled(t, skip)
        try:
            res = _away(t, use) if o.state == occ.AWAY else _home(t, active, use)
        except tvlib.TVError as exc:
            res = _problem(t, str(exc)[:80] or "the TV didn't answer")
        except Exception as exc:  # noqa: BLE001 - one TV must not stop the others
            log.exception("Occupancy work on %s failed", t)
            res = _problem(t, str(exc)[:80] or type(exc).__name__)
        if res == _DONE:
            TV.objects.filter(id=t.id).update(occ_gen=o.gen)
            _problems.pop(t.id, None)
            _first_woke.pop(t.id, None)
            log.info("%s: %s", t, "cleared and off" if o.state == occ.AWAY else "ready")
    refresh()


def refresh(now=None):
    """Work out the phase and detail the hub sees from how far the TVs are."""
    now = now or timezone.now()
    o = row()
    tvs = _tvs()
    left = [t for t in tvs if t.occ_gen != o.gen]
    verb = "cleared" if o.state == occ.AWAY else "ready"
    if not tvs:
        phase, detail = occ.DONE, "No TVs"
    elif not left:
        phase, detail = occ.DONE, f"All {len(tvs)} TVs {verb}" if len(tvs) > 1 else f"The TV is {verb}"
    else:
        detail = f"{len(tvs) - len(left)} of {len(tvs)} TVs {verb}"
        problems = [(t, _problems.get(t.id)) for t in left]
        why = [f"{t.name}: {p[0]}" for t, p in problems if p]
        if why:
            detail += "; " + "; ".join(why)
        limit = AWAY_PARTIAL if o.state == occ.AWAY else HOME_PARTIAL
        late = o.since is not None and (now - o.since).total_seconds() >= limit
        stuck = all(p and p[1] for _, p in problems)
        phase = occ.PARTIAL if late or stuck else occ.WORKING
    detail = detail[:occ.MAX_DETAIL]
    if (phase, detail) != (o.phase, o.detail):
        Occupancy.objects.filter(id=1, gen=o.gen).update(phase=phase, detail=detail, updated=now)


def _auto_home(o):
    """A stay that started after the lodge went away means people are here."""
    if o.state != occ.AWAY or service.last_seen is None:
        return False
    cur = service.last_seen[0]
    if cur is None or cur.key[:64] == o.away_stay_key:
        return False
    if cur.arrival is not None:
        # An edited booking gets a new key too: only a stay arriving after away counts.
        if not (o.away_at and cur.arrival > o.away_at):
            return False
    elif o.away_stay_key == "?":
        return False  # can't tell it from the stay that was on when it went away
    log.info("Stay %s started while away: Frame goes home", cur.key)
    return _set(occ.HOME, ("auto:" + cur.key)[:occ.MAX_REQUEST_ID])


def _problem(t, why, stuck=False):
    _problems[t.id] = (why, stuck)
    return _STUCK if stuck else _WORKING


def _probe(t):
    """The TV's description, or None if it can't be reached."""
    try:
        return tvlib.describe(t.host)
    except tvlib.Offline:
        sync.note_offline(t.id)
        if t.online:
            TV.objects.filter(id=t.id).update(online=False)
        return None


def _wake(t):
    if t.mac and time.monotonic() - _woke.get(t.id, -WAKE_EVERY) >= WAKE_EVERY:
        _woke[t.id] = time.monotonic()
        _first_woke.setdefault(t.id, _woke[t.id])
        tvlib.wake_on_lan(t.host, t.mac)


def _booting(t):
    """True while a TV Frame just powered up (outlet or Wake-on-LAN) may still be starting."""
    now = time.monotonic()
    return any(s is not None and now - s < BOOT_WAIT for s in (_socket_on.get(t.id), _first_woke.get(t.id)))


def socket_state(t):
    """The TV's outlet: "on", "off", something else (unavailable) or None if unknown."""
    from bdh_sdk import ha

    s = ha.get_entity_state(t.socket)
    return (s or {}).get("state")


def _set_socket(t, on):
    from bdh_sdk import ha

    ok, err = ha.call_service("switch", "turn_on" if on else "turn_off", t.socket)
    if not ok:
        log.warning("%s: couldn't turn its outlet %s: %s", t, "on" if on else "off", err)
        return False
    log.info("%s: outlet %s", t, "on" if on else "off")
    if on:
        _socket_on[t.id] = time.monotonic()
        sync.note_offline(t.id)  # it starts up from scratch: let it settle first
    else:
        _socket_on.pop(t.id, None)
        TV.objects.filter(id=t.id).update(online=False, asleep=False)
    return True


def _socket_off(t):
    if not t.socket or socket_state(t) == "off":
        return _DONE
    return _DONE if _set_socket(t, False) else _problem(t, "its outlet didn't answer")


def _note_power(t, value):
    """Remember how the TV was before away (the first look wins)."""
    if not t.occ_power:
        t.occ_power = value
        TV.objects.filter(id=t.id).update(occ_power=value)


def _away(t, use):
    has = Placement.objects.filter(tv=t).exists()
    if not use and not has:
        return _DONE  # left alone
    d = _probe(t)
    if d is None:
        if use:
            _note_power(t, power.STANDBY)  # off the network: it was off
        if not has:
            return _socket_off(t) if use else _DONE
        # Frame's photos are still on a TV it can't reach: power it up to clear them.
        if use and t.socket and socket_state(t) == "off":
            if not _set_socket(t, True):
                return _problem(t, "its outlet didn't answer", stuck=True)
            return _problem(t, "turned its outlet on to clear it")
        _wake(t)
        return _problem(t, "can't be reached; its photos are still on it", stuck=not _booting(t))
    if not sync.settled(t.id):
        return _problem(t, "starting up")
    if use and t.id not in _socket_on:
        _note_power(t, power.ON if d["on"] else power.STANDBY)
    if has:
        if not t.token:
            return _problem(t, "not paired; its photos can't be cleared", stuck=True)
        if not d["on"]:
            tvlib.power_on(t.host, t.token, t.ip_token, t.mac)
            TV.objects.filter(id=t.id).update(online=True, asleep=False)
            _powered.add(t.id)
        if not _clear(t):
            return _problem(t, "some photos are still on it")
    if use or t.id in _powered:
        _standby(t)
    _powered.discard(t.id)
    return _socket_off(t) if use else _DONE


def _standby(t):
    if t.token or t.ip_token:
        try:
            power._switch(t, False)
        except tvlib.TVError as exc:  # the outlet going off (if any) covers it
            log.info("%s didn't go to standby: %s", t, exc)

def _clear(t):
    """Take every photo Frame put on ``t`` off it; True when none are left."""
    client = tvlib.client(t.host, t.token)
    try:
        on_tv = client.my_photos()
        ids = [pl.content_id for pl in Placement.objects.filter(tv=t) if pl.content_id in on_tv]
        if ids:
            client.delete(ids)
            on_tv = client.my_photos()  # only what really went counts
        Placement.objects.filter(tv=t).exclude(content_id__in=on_tv).delete()
        try:
            client.set_slideshow(0, False)
            TV.objects.filter(id=t.id).update(slideshow="off")
        except tvlib.NotPaired:
            raise
        except tvlib.TVError:
            pass
    finally:
        client.close()
        if getattr(client, "new_token", None):
            TV.objects.filter(id=t.id).update(token=client.new_token)
    sync._synced.pop(t.id, None)
    left = Placement.objects.filter(tv=t).count()
    if left:
        log.info("%s: %d of Frame's photos are still on it", t, left)
    else:
        log.info("%s: Frame's photos cleared", t)
    return not left


def _home(t, active, use):
    if not use:
        # Left alone since away: only undo what Frame did to it then.
        if t.occ_power and t.socket and socket_state(t) == "off":
            _set_socket(t, True)
        TV.objects.filter(id=t.id).update(occ_power="")
        return _DONE
    if t.socket and socket_state(t) == "off" and not _booting(t):
        # Only "off" is off: an unavailable switch may still be powering the TV.
        if not _set_socket(t, True):
            return _problem(t, "its outlet didn't answer", stuck=True)
        return _problem(t, "starting up")
    d = _probe(t)
    if d is None:
        _wake(t)
        return _problem(t, "can't be reached", stuck=not _booting(t))
    if not sync.settled(t.id):
        return _problem(t, "starting up")
    if t.token:
        if not d["on"]:
            tvlib.power_on(t.host, t.token, t.ip_token, t.mac)
            TV.objects.filter(id=t.id).update(online=True, asleep=False)
            _powered.add(t.id)
        t = TV.objects.get(id=t.id)
        if not sync.sync_tv(t, active, use=True):
            return _problem(t, TV.objects.get(id=t.id).error or "sending photos")
        # Back to standby unless it was on before away, but only a TV Frame turned on:
        # one somebody turned on meanwhile stays on.
        if t.occ_power != power.ON and (t.id in _powered or t.id in _socket_on):
            _standby(t)
    TV.objects.filter(id=t.id).update(occ_power="")
    _socket_on.pop(t.id, None)
    _powered.discard(t.id)
    return _DONE

def reset():
    """Tests: forget everything in memory."""
    _problems.clear()
    _woke.clear()
    _first_woke.clear()
    _socket_on.clear()
    _powered.clear()
