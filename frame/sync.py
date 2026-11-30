"""Make each TV's My Photos match what Frame wants there.

Deletes come first (privacy: family photos leave the TV before guest photos
go up). Photos on the TV that Frame didn't upload are never touched (an upload the TV
didn't confirm is found by what turned up on the TV while it was going up).
"""
import logging
import threading
import time

from django import db
from django.utils import timezone

from . import discovery, images, service, tv as tvlib
from .models import TV, Placement

log = logging.getLogger(__name__)

#: How often Frame asks an unpaired TV to let it in (each ask pops up on the TV).
PAIR_RETRY = 30 * 60
#: How long a pairing result (denied, timed out...) is shown on the TVs page.
PAIR_RESULT_FOR = 10 * 60
#: A TV whose photos and slideshow haven't changed is only re-checked this
#: often (every check opens a connection to the TV; they don't like many).
RECHECK = 10 * 60
#: Uploads the TV doesn't confirm (see tv.ReplyLost) before a pass gives up on it, and how
#: long to look for the photo such an upload left on the TV.
MAX_LOST = 3
LANDED_WAIT = 15
LANDED_POLL = 3
_pair_tries = {}  # tv id -> time.monotonic() of the last ask
_asking = {}  # tv id -> time.monotonic() a paired TV answered with its Allow prompt
#: Shown under a paired TV that put up its Allow prompt for Frame.
ALLOW_ERROR = "The TV is asking to allow BDH Frame"
_pair_status = {}  # tv id -> {"state", "message", "at"}
_pair_lock = threading.Lock()
_synced = {}  # tv id -> (fingerprint, time.monotonic()) of the last good sync
_restart = set()  # tv ids to put back on a photo with the slideshow running
_uploading = {}  # tv id -> [sent, total] while photos are going up
#: A TV that dropped off the network is left alone until it has answered this long:
#: one whose outlet just came back on is still starting up.
SETTLE = 180
_down = set()  # tv ids seen unreachable since Frame started
_up_since = {}  # tv id -> time.monotonic() it started answering again


class Abort(Exception):
    """The lodge is going away: stop sending photos."""


def note_offline(tv_id):
    _down.add(tv_id)
    _up_since.pop(tv_id, None)


def settled(tv_id):
    """False while a TV that was unreachable hasn't answered for :data:`SETTLE` yet."""
    if tv_id not in _down:
        return True
    since = _up_since.setdefault(tv_id, time.monotonic())
    if time.monotonic() - since < SETTLE:
        return False
    _down.discard(tv_id)
    _up_since.pop(tv_id, None)
    return True


def _going_away():
    from . import occupancy

    return occupancy.going_away()


def uploading(tv_id):
    """``{"done", "total"}`` while Frame is sending photos to the TV, else None."""
    up = _uploading.get(tv_id)
    return {"done": up[0], "total": up[1]} if up else None


def restart_slideshows(tv_id=None):
    """Someone pressed a TV's play button: on the next pass the slideshow is sent
    again. Returns how many TVs that is (0: not a paired TV)."""
    qs = TV.objects.exclude(token="")
    if tv_id is not None:
        qs = qs.filter(id=tv_id)
    ids = list(qs.values_list("id", flat=True))
    _restart.update(ids)
    return len(ids)

#: Pairing states shown on the TVs page.
WAITING, PAIRED, DENIED, TIMEOUT, STANDBY, OFFLINE, FAILED = (
    "waiting", "paired", "denied", "timeout", "standby", "offline", "failed")


def asking_allow(tv_id):
    """True while a paired TV is waiting on its Allow prompt (Frame stays away meanwhile)."""
    asked = _asking.get(tv_id)
    return asked is not None and time.monotonic() - asked < PAIR_RETRY


def pair_waiting(tv_id):
    """True while the TV is showing Frame's Allow prompt."""
    st = _pair_status.get(tv_id)
    return bool(st) and st["state"] == WAITING and time.monotonic() - st["at"] < tvlib.PAIR_TIMEOUT + 5


def pair_status(tv_id):
    """The last pairing attempt for the TVs page: ``{"state", "message", "seconds_left"}`` or None."""
    st = _pair_status.get(tv_id)
    if not st:
        return None
    age = time.monotonic() - st["at"]
    if st["state"] == WAITING:
        if age >= tvlib.PAIR_TIMEOUT + 5:
            return None
        return {"state": WAITING, "message": "", "seconds_left": max(0, int(tvlib.PAIR_TIMEOUT - age))}
    if age >= PAIR_RESULT_FOR:
        return None
    return {"state": st["state"], "message": st["message"], "seconds_left": 0}


def _set_pair_status(tv_id, state, message=""):
    _pair_status[tv_id] = {"state": state, "message": message[:200], "at": time.monotonic()}


def _close_db():
    db.connection.close()


def _pair(tv_id, host):
    try:
        token = tvlib.do_pair(host)
    except tvlib.Standby as exc:
        _set_pair_status(tv_id, STANDBY, str(exc))
    except tvlib.Offline as exc:
        _set_pair_status(tv_id, OFFLINE, str(exc))
    except tvlib.PairDenied as exc:
        _set_pair_status(tv_id, DENIED, str(exc))
    except tvlib.PairTimeout as exc:
        _set_pair_status(tv_id, TIMEOUT, str(exc))
    except Exception as exc:  # noqa: BLE001 - shown on the TVs page
        _set_pair_status(tv_id, FAILED, str(exc) or type(exc).__name__)
    else:
        try:
            TV.objects.filter(id=tv_id).update(token=token, error="")
        finally:
            _close_db()
        _set_pair_status(tv_id, PAIRED)
        _asking.pop(tv_id, None)
        log.info("TV %s at %s paired", tv_id, host)
        service.wake_worker()
        return
    log.info("TV %s at %s didn't pair: %s", tv_id, host, _pair_status[tv_id]["state"])


def _start_pair(t, now):
    _pair_tries[t.id] = now
    _set_pair_status(t.id, WAITING)
    _spawn(_pair, t.id, t.host)


def maybe_pair(t):
    """Ask ``t`` to let Frame in, unless it was asked recently. Returns True if asked now."""
    now = time.monotonic()
    with _pair_lock:
        last = _pair_tries.get(t.id)
        if last is not None and now - last < PAIR_RETRY:
            return False
        _start_pair(t, now)
    return True


def pair_now(t):
    """An admin pressed Pair: ask the TV right away (unless it's already asking)."""
    with _pair_lock:
        if pair_waiting(t.id):
            return False
        _start_pair(t, time.monotonic())
    return True


def _spawn(fn, *args):
    threading.Thread(target=fn, args=args, name="frame-pair", daemon=True).start()


def sync_all(active=None):
    skip = discovery.skipped()
    for t in TV.objects.all():
        if t.host.startswith(discovery.MOVED):
            continue
        if _going_away():
            return
        use = discovery.enabled(t, skip)
        # A TV an admin excluded still gets Frame's photos taken off it.
        if not use and not t.placements.exists():
            continue
        try:
            sync_tv(t, active, use=use)
        except Exception:  # noqa: BLE001 - one TV must not stop the others
            log.exception("Sync of %s failed", t)


def _mark(t, **fields):
    for k, v in fields.items():
        setattr(t, k, v)
    t.save(update_fields=list(fields))


def sync_tv(t, active=None, use=True):
    """Sync one TV; returns True if it is now up to date. ``use=False`` empties it."""
    try:
        d = tvlib.describe(t.host)
    except tvlib.Offline:
        _synced.pop(t.id, None)
        note_offline(t.id)
        if t.online:
            _mark(t, online=False)
        return False
    if d.get("mac") and d["mac"] != t.mac:
        _mark(t, mac=d["mac"])
    if not d["on"]:
        _synced.pop(t.id, None)  # it may lose its slideshow while off: check it all when it's back
        _mark(t, online=False, asleep=True)
        return False
    if not settled(t.id):
        return False
    if t.asleep:
        _mark(t, asleep=False)
    now = timezone.now()
    if not t.token:
        _mark(t, online=True, last_seen=now, error="Not paired")
        if use:
            maybe_pair(t)
        return False
    asked = _asking.get(t.id)
    if asked is not None and time.monotonic() - asked < PAIR_RETRY:
        _mark(t, online=True, last_seen=now)  # leave it alone: each try puts the prompt up again
        return False
    wanted = service.wanted_on(t, active) if use else []
    fp = _fingerprint(t, wanted, use)
    last = _synced.get(t.id)
    if last and last[0] == fp and time.monotonic() - last[1] < RECHECK and not t.error and t.id not in _restart:
        _mark(t, online=True, last_seen=now)
        return True
    # On as soon as it answers: a first sync can spend minutes uploading.
    if not t.online:
        _mark(t, online=True, last_seen=now)
    client = tvlib.client(t.host, t.token)
    try:
        ok = _sync(t, client, wanted, now, use)
    except Abort:
        _synced.pop(t.id, None)
        log.info("%s: stopped sending photos; the lodge is going away", t)
        return False
    except tvlib.NotPaired as exc:
        _synced.pop(t.id, None)
        _mark(t, online=True, last_seen=now, token="", error="The TV stopped allowing Frame; it will ask again")
        log.warning("%s unpaired: %s", t, exc)
        return False
    except tvlib.WaitingForAllow as exc:
        _synced.pop(t.id, None)
        _asking[t.id] = time.monotonic()
        _mark(t, online=True, last_seen=now, error=ALLOW_ERROR)
        log.warning("%s is asking to allow Frame (%s); trying again in %d min", t, exc, PAIR_RETRY // 60)
        return False
    except tvlib.TVError as exc:
        _synced.pop(t.id, None)
        _mark(t, online=True, last_seen=now, error=str(exc)[:250])
        log.warning("%s: %s", t, exc)
        return False
    finally:
        client.close()
        _uploading.pop(t.id, None)
        _restart.discard(t.id)
        if getattr(client, "new_token", None) and t.token:
            log.info("%s gave Frame a new token; saved", t)
            TV.objects.filter(id=t.id).update(token=client.new_token)
            t.token = client.new_token
    wanted = service.wanted_on(t, active) if use else []
    if ok:
        _synced[t.id] = (_fingerprint(t, wanted, use), time.monotonic())
    _asking.pop(t.id, None)
    return ok


def _landed(t, client, on_tv, sure=True):
    """The photo an upload that lost its reply left on the TV, if it can be told apart.

    One new photo is it, unless an earlier lost upload in the pass never turned up
    (``sure=False``): it could be that one. Otherwise which is which can't be known: they
    all go, and the photos get sent again.
    """
    deadline = time.monotonic() + LANDED_WAIT
    while True:
        new = client.my_photos() - on_tv
        if len(new) == 1 and sure:
            cid = new.pop()
            on_tv.add(cid)
            log.info("%s: kept %s; the TV didn't confirm it", t, cid)
            return cid
        if new:
            client.delete(new)
            log.info("%s: took off %d photo(s) the TV didn't confirm", t, len(new))
            return None
        if time.monotonic() >= deadline:
            log.info("%s: a photo the TV didn't confirm never showed up", t)
            return None
        time.sleep(LANDED_POLL)


def _keep_off(photo, t):
    if photo.all_tvs:
        photo.all_tvs = False
        photo.save(update_fields=["all_tvs"])
        photo.tvs.set(TV.objects.exclude(id=t.id))
    else:
        photo.tvs.remove(t)


def _fingerprint(t, wanted, use):
    """What Frame wants on ``t``; when it is unchanged the TV needs no visit."""
    return (use, tuple(p.id for p in wanted), service.slideshow_value(bool(wanted)),
            tuple(Placement.objects.filter(tv=t).order_by("id").values_list("id", "photo_id", "framed")))


def _sync(t, client, wanted, now, use=True):
    on_tv = client.my_photos()
    wanted_ids = {p.id for p in wanted}
    placements = list(Placement.objects.filter(tv=t))

    # 1. Take off everything that shouldn't be there (or vanished from the TV).
    gone = [pl for pl in placements if pl.photo_id is None or pl.photo_id not in wanted_ids]
    live = [pl for pl in placements if pl not in gone]
    missing = [pl for pl in live if pl.content_id not in on_tv]
    # Someone deleted our photo on the TV: keep it off that TV rather than send it
    # again. All of them gone at once is a reset TV, not a choice, so those go back.
    if missing and not (len(missing) == len(live) > 1):
        for pl in missing:
            _keep_off(pl.photo, t)
        dropped = {pl.photo_id for pl in missing}
        wanted = [p for p in wanted if p.id not in dropped]
        wanted_ids -= dropped
        log.info("%s: %d photo(s) deleted on the TV; kept off it", t, len(missing))
    # Sent before photos were framed for the TV (maybe with a matte, which crashes
    # the TV's art app): take them off and send them again.
    old = [pl for pl in live if not pl.framed and pl not in missing and pl.photo_id in wanted_ids]
    if old:
        log.info("%s: re-sending %d photo(s) framed", t, len(old))
        gone += old
    to_delete = [pl.content_id for pl in gone if pl.content_id in on_tv]
    deleted = {pl.content_id for pl in gone}
    if to_delete:
        client.delete(to_delete)
        on_tv -= set(to_delete)
    Placement.objects.filter(id__in=[pl.id for pl in gone + missing]).delete()

    # 2. Upload what's wanted but not there.
    placed = {pl.photo_id: pl.content_id for pl in placements if pl not in gone and pl not in missing}
    uploaded = []
    todo = [p for p in wanted if p.id not in placed]
    if todo:
        # Counted against everything the TV gets, so a resumed sync doesn't look like a fresh start.
        _uploading[t.id] = [len(wanted) - len(todo), len(wanted)]
    lost, late, aborted = 0, False, False
    for p in todo:
        if _going_away():
            aborted = True
            break
        try:
            data = service.read_image(p)
        except FileNotFoundError:  # deleted while this sync ran; it goes next pass
            _uploading[t.id][1] -= 1
            continue
        try:
            cid = client.upload(images.for_tv(data))
        except tvlib.ReplyLost:
            lost += 1
            cid = _landed(t, client, on_tv, sure=not late)
            if not cid:
                if lost >= MAX_LOST:
                    raise
                late = True
                continue  # it goes next pass
        if not cid:
            raise tvlib.TVError("The TV didn't accept a photo")
        Placement.objects.create(photo=p, tv=t, content_id=cid, framed=True)
        placed[p.id] = cid
        on_tv.add(cid)
        uploaded.append(p)
        _uploading[t.id][0] += 1
    if late:
        # A lost upload whose photo turned up after Frame stopped looking for it.
        strays = client.my_photos() - on_tv
        if strays:
            client.delete(strays)
            log.info("%s: took off %d photo(s) the TV didn't confirm", t, len(strays))
    if aborted:
        raise Abort

    # 3. Show a just-added photo right away (otherwise it waits its turn in the
    # slideshow), and never leave a photo that's no longer wanted on screen.
    ours = set(placed.values())
    showed = False
    if ours and client.art_mode():
        cur = client.current()
        if uploaded:
            newest = max(uploaded, key=lambda p: p.added_at)
            client.show(placed[newest.id])
            showed = True
        # Something we just took off is still on screen. Anything else (their
        # own photo, Samsung art) was picked on the TV; leave it.
        elif cur in deleted or (cur.startswith("MY_") and cur not in on_tv):
            client.show(placed[wanted[0].id])
            showed = True

    # 4. Slideshow over My Photos (off when there's nothing of ours to show).
    # Asked of the TV, not remembered: a reboot or someone using the TV's
    # menus can change it. Picking a photo (step 3) can stop it, so it is
    # always sent again after that.
    show = service.slideshow_value(bool(ours))
    try:
        on = client.slideshow()
    except tvlib.NotPaired:
        raise
    except tvlib.TVError:  # an older TV that can't say: trust what Frame last sent
        on = t.slideshow
    # Start slideshow: sending the slideshow is all it takes, even from the Art
    # Store or with Art Mode off (tried on the Sun Peaks TV); the TV switches over.
    restart = t.id in _restart
    if show != on or ((showed or restart) and show != "off"):
        if show == "off":
            client.set_slideshow(0, False)
        else:
            minutes, shuffle = show.split(":")
            client.set_slideshow(int(minutes), shuffle == "1")
    t.slideshow = show

    _mark(t, online=True, last_seen=now, last_sync=now, error="",
          unmanaged=len(on_tv - ours), slideshow=t.slideshow)
    return not late  # a skipped photo goes on the next pass, not in RECHECK
