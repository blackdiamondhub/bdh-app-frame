import json
import logging

from django.core import signing
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from bdh_sdk.auth import is_admin

from . import discovery, images, occupancy, power, service, sync, tv as tvlib, worker
from .models import FAMILY, GUEST, TV, GuestStay, Photo, Placement

log = logging.getLogger(__name__)

ADMIN = "admin"
#: A phone an admin handed the family-photo QR code to.
FAMILY_LINK = "family"
FAMILY_SALT = "frame.family-link"
FAMILY_LINK_AGE = 30 * 60
MAX_UPLOAD = 25 * 1024 * 1024


def _error(msg, status=400):
    return JsonResponse({"error": str(msg)}, status=status)


def _body(request):
    try:
        data = json.loads(request.body or b"{}")
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


# --- who is asking ---------------------------------------------------------------

class Who:
    """``role`` is "admin", "guest" or None; ``stay`` the active guest stay (if any)."""

    def __init__(self, role, stay, secret=None):
        self.role, self.stay, self.secret = role, stay, secret


def _who(request):
    """Someone at a hub screen (through the hub's proxy)."""
    stay = service.active_stay()
    if is_admin(request):
        return Who(ADMIN, stay)
    if stay is not None and service.guest_uploads_on():
        return Who(GUEST, stay)
    return Who(None, stay)


def _who_link(secret):
    """A phone, from the link in a QR code: a guest stay's link (good for that
    stay only) or an admin's family-photo link (good for FAMILY_LINK_AGE)."""
    if ":" in secret:
        try:
            signing.loads(secret, salt=FAMILY_SALT, max_age=FAMILY_LINK_AGE)
        except signing.BadSignature:
            return Who(None, None, secret)
        return Who(FAMILY_LINK, service.active_stay(), secret)
    stay = GuestStay.objects.filter(link_secret=secret, ended_at__isnull=True).first()
    if stay is None or not service.guest_uploads_on():
        return Who(None, None, secret)
    return Who(GUEST, stay, secret)


def _family_link(request):
    token = signing.dumps({"f": 1}, salt=FAMILY_SALT, compress=False)
    return request.build_absolute_uri(reverse("frame_guest", args=[token]))


def _visible(who):
    """Photos ``who`` may see. Family photos are only ever for admins."""
    if who.role == ADMIN:
        return Photo.objects.all()
    if who.role == FAMILY_LINK:
        return Photo.objects.filter(kind=FAMILY)
    if who.role == GUEST:
        return Photo.objects.filter(kind=GUEST, stay=who.stay)
    return Photo.objects.none()


# --- payloads ----------------------------------------------------------------------

def _thumb_url(who, p, big=False):
    if who.secret:
        return reverse("frame_guest_image" if big else "frame_guest_thumb", args=[who.secret, p.id])
    return reverse("frame_image" if big else "frame_thumb", args=[p.id])


def _photo(who, p, sent):
    return {"id": p.id, "kind": p.kind, "thumb": _thumb_url(who, p),
            "image": _thumb_url(who, p, big=True), "all_tvs": p.all_tvs,
            "tvs": [t.id for t in p.tvs.all()], "sent": sorted(sent.get(p.id, ())),
            "added": p.added_at.isoformat(), "portrait": p.height > p.width}


def _tv(t, admin):
    d = {"id": t.id, "name": t.name, "online": t.online, "paired": bool(t.token),
         "uploading": sync.uploading(t.id), "asking_allow": sync.asking_allow(t.id), **_power(t)}
    if admin:
        d.update(host=t.host, model=t.model, pairing=sync.pair_waiting(t.id), error=t.error,
                 unmanaged=t.unmanaged, last_sync=t.last_sync.isoformat() if t.last_sync else None)
    return d


def _power(t):
    """The power button's state: ``power`` on/standby/offline, ``can_power``, ``powering`` on/off/None."""
    return {"power": power.state(t), "can_power": power.can(t), "powering": power.pending(t.id),
            "power_error": power.failed(t.id)}


def _link(request, stay):
    return request.build_absolute_uri(reverse("frame_guest", args=[stay.link_secret]))


def _sent(photos):
    """photo id -> ids of the TVs it is on."""
    out = {}
    for pid, tid in Placement.objects.filter(photo__in=photos).values_list("photo_id", "tv_id"):
        out.setdefault(pid, set()).add(tid)
    return out


def _state(request, who):
    stay = who.stay
    photos = list(_visible(who).prefetch_related("tvs"))
    sent = _sent(photos)
    out = {
        "role": who.role,
        "guest_uploads": service.guest_uploads_on(),
        "tvs": [_tv(t, who.role == ADMIN) for t in discovery.usable_tvs()] if who.role else [],
        "photos": [_photo(who, p, sent) for p in photos],
        "stay": None,
        "limit": service.GUEST_LIMIT if who.role == GUEST else service.FAMILY_LIMIT,
    }
    if stay is not None and who.role is not None:
        ends = service.stay_ends(stay)
        out["stay"] = {
            "guest": stay.guest,
            "checkout": timezone.localtime(stay.checkout, service.tz()).date().isoformat()
            if stay.checkout else None,
            "ends": ends.isoformat() if ends else None,
            "photos": Photo.objects.filter(stay=stay).count(),
        }
        if who.role == ADMIN or (who.role == GUEST and not who.secret):
            out["stay"]["link"] = _link(request, stay)
    if who.role == ADMIN:
        out["settings"] = {
            "shuffle": service.flag("shuffle", True),
        }
    if who.role is not None:
        out["interval"] = service.interval()
        out["intervals"] = [list(c) for c in service.INTERVALS]
    return out


# --- hub pages -----------------------------------------------------------------------

@require_GET
def index(request):
    return render(request, "frame/index.html", {})


@never_cache
@require_GET
def api_state(request):
    return JsonResponse(_state(request, _who(request)))


@never_cache
@require_GET
def qr(request):
    """QR code for the guests' link, or (``?for=family``, admins) a family-photo link."""
    from bdh_sdk.qr import qr_svg

    who = _who(request)
    if request.GET.get("for") == "family":
        if who.role != ADMIN:
            raise Http404
        url = _family_link(request)
    else:
        if who.role is None or who.stay is None:
            raise Http404
        url = _link(request, who.stay)
    resp = HttpResponse(qr_svg(url), content_type="image/svg+xml")
    resp["Cache-Control"] = "no-store"
    return resp

def _upload(request, who):
    if who.role is None:
        return _error("Uploading isn't open right now", 403)
    f = request.FILES.get("photo")
    if f is None:
        return _error("No photo")
    if f.size > MAX_UPLOAD:
        return _error("That photo is too large")
    tvs = request.POST.get("tvs", "all")
    tv_ids = None if tvs in ("", "all") else tvs.split(",")
    kind = FAMILY if who.role in (ADMIN, FAMILY_LINK) else GUEST
    try:
        p = service.add_photo(f.read(), kind, stay_obj=who.stay, tv_ids=tv_ids)
    except (service.Invalid, images.BadImage) as exc:
        return _error(exc)
    return JsonResponse({"photo": _photo(who, p, _sent([p]))})


def _edit_photo(request, who, photo_id):
    data = _body(request)
    if data is None:
        return _error("Expected a JSON object")
    p = _visible(who).filter(id=photo_id).first()
    if p is None:
        return _error("That photo is gone", 404)
    op = data.get("op")
    if op == "delete":
        service.delete_photos(Photo.objects.filter(id=p.id))
        return JsonResponse({"deleted": p.id})
    if op == "tvs":
        tvs = data.get("tvs")
        try:
            service.set_targets(p, None if tvs in (None, "all") else list(tvs))
        except (service.Invalid, TypeError) as exc:
            return _error(exc)
        return JsonResponse({"photo": _photo(who, p, _sent([p]))})
    return _error("Unknown op")


def _thumb(who, photo_id, big=False):
    """The photo's thumbnail, or (``big``) the full photo for the viewer."""
    p = _visible(who).filter(id=photo_id).first()
    if p is None:
        raise Http404
    try:
        with service.storage().open(p.image_name if big else p.thumb_name, "rb") as f:
            data = f.read()
    except OSError:
        raise Http404 from None
    resp = HttpResponse(data, content_type="image/jpeg")
    resp["Cache-Control"] = "private, max-age=3600"
    return resp


def _set_interval(request, who):
    """Anyone who can use the app may change how often the TVs change photo."""
    if who.role is None:
        return _error("Changing the TVs isn't open right now", 403)
    data = _body(request)
    if data is None:
        return _error("Expected a JSON object")
    try:
        v = service.set_interval(data.get("interval"))
    except service.Invalid as exc:
        return _error(exc)
    return JsonResponse({"interval": v})


@require_POST
def api_upload(request):
    return _upload(request, _who(request))


@require_POST
def api_interval(request):
    return _set_interval(request, _who(request))


def _restart(who, request):
    """Anyone who can use the app may put a TV back on its slideshow."""
    if who.role is None:
        return _error("Changing the TVs isn't open right now", 403)
    tv = (_body(request) or {}).get("tv")
    if tv is not None and (isinstance(tv, bool) or not isinstance(tv, int)):
        return _error("Pick a TV", 400)
    if not sync.restart_slideshows(tv):
        return _error("That TV isn't set up yet", 404)
    worker.poke()
    return JsonResponse({"ok": True})


@require_POST
def api_restart(request):
    return _restart(_who(request), request)


def _switch(who, request):
    """Anyone who can use the app may turn a TV off (standby) or back on."""
    if who.role is None:
        return _error("Changing the TVs isn't open right now", 403)
    data = _body(request) or {}
    tv, on = data.get("tv"), data.get("on")
    if isinstance(tv, bool) or not isinstance(tv, int) or not isinstance(on, bool):
        return _error("Pick a TV, and on or off")
    t = next((x for x in discovery.usable_tvs() if x.id == tv), None)
    if t is None:
        return _error("That TV is gone", 404)
    if not power.can(t):
        return _error("Frame can't reach " + t.name + " right now" if t.token or t.ip_token
                      else t.name + " isn't set up yet", 409)
    if not power.request(t, on):
        return _error(t.name + " is already turning " + (power.pending(t.id) or ("on" if on else "off")), 409)
    return JsonResponse({"ok": True, **_power(t)})


@require_POST
def api_power(request):
    return _switch(_who(request), request)


@require_POST
def api_photo(request, photo_id):
    return _edit_photo(request, _who(request), photo_id)


@require_GET
def thumb(request, photo_id):
    return _thumb(_who(request), photo_id)


@require_GET
def image(request, photo_id):
    return _thumb(_who(request), photo_id, big=True)


# --- admin: the stay ----------------------------------------------------------------

@require_POST
def api_stay(request):
    if not is_admin(request):
        return _error("Only an admin can end a guest stay", 403)
    data = _body(request)
    if data is None or data.get("op") != "end":
        return _error("Unknown op")
    stay = service.active_stay()
    if stay is None:
        return _error("No guests are staying", 404)
    service.end_stay(stay, timezone.now(), "ended by an admin")
    return JsonResponse({"ended": True})


# --- guest phones (link from the QR code) ---------------------------------------------------

@never_cache
@require_GET
def guest(request, secret):
    who = _who_link(secret)
    if who.role is None:
        return render(request, "frame/guest_over.html", {}, status=404)
    return render(request, "frame/guest.html", {"secret": secret, "family": who.role == FAMILY_LINK})


@never_cache
@require_GET
def guest_state(request, secret):
    who = _who_link(secret)
    if who.role is None:
        return _error("This link has expired", 404)
    return JsonResponse(_state(request, who))


@require_POST
def guest_upload(request, secret):
    who = _who_link(secret)
    if who.role is None:
        return _error("This link has expired", 404)
    return _upload(request, who)


@require_POST
def guest_interval(request, secret):
    who = _who_link(secret)
    if who.role is None:
        return _error("This link has expired", 404)
    return _set_interval(request, who)


@require_POST
def guest_restart(request, secret):
    who = _who_link(secret)
    if who.role is None:
        return _error("This link has expired", 404)
    return _restart(who, request)


@require_POST
def guest_power(request, secret):
    who = _who_link(secret)
    if who.role is None:
        return _error("This link has expired", 404)
    return _switch(who, request)


@require_POST
def guest_photo(request, secret, photo_id):
    who = _who_link(secret)
    if who.role is None:
        return _error("This link has expired", 404)
    return _edit_photo(request, who, photo_id)


@require_GET
def guest_thumb(request, secret, photo_id):
    who = _who_link(secret)
    if who.role is None:
        raise Http404
    return _thumb(who, photo_id)


@require_GET
def guest_image(request, secret, photo_id):
    who = _who_link(secret)
    if who.role is None:
        raise Http404
    return _thumb(who, photo_id, big=True)


# --- admin: the TVs page (hub Settings -> Frame TV -> TVs) ------------------------------

def _admin_only(request):
    if not is_admin(request):
        raise PermissionDenied


def _tv_row(t, skip):
    return {"id": t.id, "name": t.name, "host": t.host, "model": t.model, "online": t.online,
            "paired": bool(t.token), "left_alone": not discovery.enabled(t, skip), "error": t.error,
            "last_seen": t.last_seen.isoformat() if t.last_seen else None,
            "pair": sync.pair_status(t.id), "uploading": sync.uploading(t.id),
            "asking_allow": sync.asking_allow(t.id), "socket": t.socket,
            "ip_paired": bool(t.ip_token), "ip_pair": power.ip_pair_status(t.id), **_power(t)}


def _occupancy():
    o = occupancy.status()
    return {"state": o.state, "phase": o.phase, "detail": o.detail}


def _tvs_data():
    skip = discovery.skipped()
    tvs = [t for t in TV.objects.all() if not t.host.startswith(discovery.MOVED)]
    return {"tvs": [_tv_row(t, skip) for t in tvs], "looking": worker.discovering(),
            "pair_seconds": tvlib.PAIR_TIMEOUT, "occupancy": _occupancy()}


def _switches():
    """Home Assistant switches a TV can be plugged into: ``[[entity_id, name], ...]``."""
    from bdh_sdk import ha

    try:
        states = ha.get_all_states()
    except Exception:  # noqa: BLE001 - no HA (or no permission yet): no outlets to offer
        log.info("Couldn't list Home Assistant switches", exc_info=True)
        return []
    out = [[s["entity_id"], str((s.get("attributes") or {}).get("friendly_name") or s["entity_id"])]
           for s in states if isinstance(s, dict) and occupancy.SOCKET_RE.match(str(s.get("entity_id", "")))]
    return sorted(out, key=lambda e: e[1].lower())


@never_cache
@require_GET
def tvs_page(request):
    _admin_only(request)
    return render(request, "frame/settings_tvs.html", {"active": "frame", "data": _tvs_data(),
                                                       "switches": _switches()})


@never_cache
@require_GET
def api_tvs(request):
    _admin_only(request)
    return JsonResponse(_tvs_data())


@require_POST
def api_tv_socket(request, tv_id):
    """Set (or clear) the Home Assistant switch a TV is plugged into."""
    _admin_only(request)
    t = TV.objects.filter(id=tv_id).first()
    if t is None:
        return _error("That TV is gone", 404)
    socket = (request.POST.get("socket") or "").strip()
    if socket and not occupancy.SOCKET_RE.match(socket):
        return _error("Pick a switch from the list")
    TV.objects.filter(id=t.id).update(socket=socket)
    return JsonResponse(_tvs_data())


@require_POST
def api_tv_pair(request, tv_id):
    """Ask the TV to let Frame in now; the page polls :func:`api_tvs` for the answer."""
    _admin_only(request)
    t = TV.objects.filter(id=tv_id).first()
    if t is None:
        return _error("That TV is gone", 404)
    if t.token and not sync.asking_allow(t.id):
        return _error("Frame is already paired with this TV")
    sync.pair_now(t)
    return JsonResponse(_tvs_data())


@require_POST
def api_tv_power_pair(request, tv_id):
    """Ask the TV for a power-control (IP Control) token; the page polls for the answer."""
    _admin_only(request)
    t = TV.objects.filter(id=tv_id).first()
    if t is None:
        return _error("That TV is gone", 404)
    power.ip_pair_now(t)
    return JsonResponse(_tvs_data())


@require_POST
def api_tvs_scan(request):
    _admin_only(request)
    worker.discover_now()
    return JsonResponse(_tvs_data())