import io
import json
import pathlib
import shutil
import tempfile
from datetime import datetime, timedelta, timezone as dt_timezone
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core import signing
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from bdh_sdk.storage import set_state_backend
from bdh_sdk.testing import assert_plugin_importable
from frame import discovery, images, occupancy, power, service, stay, sync, tv as tvlib, views, worker
from frame.models import FAMILY, GUEST, TV, GuestStay, Occupancy, Photo, Placement

ROOT = pathlib.Path(__file__).resolve().parent.parent
UTC = dt_timezone.utc


def jpeg(w=800, h=600, color=(200, 100, 50), exif_rotate=False):
    img = Image.new("RGB", (w, h), color)
    out = io.BytesIO()
    if exif_rotate:
        ex = Image.Exif()
        ex[0x0112] = 6  # rotate 90 CW on display
        img.save(out, "JPEG", exif=ex.tobytes())
    else:
        img.save(out, "JPEG")
    return out.getvalue()


class FakeTV:
    """A Frame's art channel, shared by every client for that host."""

    tvs = {}

    def __init__(self, host, token):
        self.host = host
        self.tv = FakeTV.tvs[host]

    def my_photos(self):
        self.tv["log"].append("list")
        if self.tv.get("standby"):
            raise tvlib.TVError("The TV is in standby")
        if self.tv.get("fail"):
            f = self.tv["fail"]
            raise f if isinstance(f, Exception) else tvlib.TVError(f)
        return set(self.tv["photos"])

    def upload(self, data):
        # The TV only ever gets exactly 16:9 at panel size, with no matte: a matted
        # non-16:9 photo crashes the real TV's art app (error 40000).
        img = Image.open(io.BytesIO(data))
        assert img.size == images.TV_SIZE, f"sent {img.size}, not the panel's 16:9"
        img.verify()
        if self.tv.get("on_upload"):
            self.tv["on_upload"]()
        # A photo from an earlier lost upload turns up now.
        self.tv["photos"] += self.tv.pop("late", [])
        self.tv["n"] += 1
        cid = f"MY_F{self.tv['n']:04d}"
        # "kept": the TV keeps the photo but never confirms it; "dropped": it never arrives;
        # "late": it arrives during the next upload.
        lose = self.tv.get("lose") or [None]
        mode = lose.pop(0)
        if mode:
            if mode == "kept":
                self.tv["photos"].append(cid)
            elif mode == "late":
                self.tv.setdefault("late", []).append(cid)
            self.tv["log"].append(("lost", cid))
            raise tvlib.ReplyLost("The TV stopped answering")
        self.tv["photos"].append(cid)
        self.tv["log"].append(("upload", cid))
        return cid

    def delete(self, ids):
        ids = list(ids)
        self.tv["photos"] = [c for c in self.tv["photos"] if c not in ids]
        self.tv["log"].append(("delete", tuple(sorted(ids))))

    def current(self):
        return self.tv["current"]

    def art_mode(self):
        return self.tv.get("art", True)

    def show(self, cid):
        self.tv["current"] = cid
        self.tv["log"].append(("show", cid))

    def set_slideshow(self, minutes, shuffle):
        self.tv["slideshow"] = (minutes, shuffle)
        self.tv["log"].append(("slideshow", minutes, shuffle))

    def slideshow(self):
        self.tv["log"].append("status")
        s = self.tv["slideshow"]
        return "off" if not s or not s[0] else f"{s[0]}:{1 if s[1] else 0}"

    def close(self):
        pass


def make_fake_tv(host, photos=("MY_F0001",), current="MY_F0001"):
    FakeTV.tvs[host] = {"photos": list(photos), "current": current, "log": [], "n": 100, "slideshow": None}
    return FakeTV.tvs[host]


def cur(key="k1", guest="Henderson family", checkout=None, admin=False, arrival=None):
    return stay.Current(key=key, guest=guest, checkout=checkout or datetime(2026, 11, 29, 11, tzinfo=UTC),
                        admin=admin, arrival=arrival)


class Base(TestCase):
    def setUp(self):
        self.media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media, ignore_errors=True)
        o = override_settings(MEDIA_ROOT=self.media)
        o.enable()
        self.addCleanup(o.disable)
        FakeTV.tvs = {}
        tvlib.set_factory(FakeTV, pairer=lambda host: "tok-" + host)
        self.addCleanup(tvlib.set_factory)
        p = patch("frame.tv.describe", side_effect=lambda host: {"uid": "uuid-" + host, "name": "Living Room",
                                                                  "model": "QN55LS03", "frame": True,
                                                                  "on": host in FakeTV.tvs})
        p.start()
        self.addCleanup(p.stop)
        self.hub_stay = None
        p2 = patch("frame.stay.current", side_effect=lambda: self.hub_stay)
        p2.start()
        self.addCleanup(p2.stop)
        self.settings = {}
        real_setting = service.setting
        p3 = patch("frame.service.setting", side_effect=lambda k, d: self.settings.get(k, real_setting(k, d)))
        p3.start()
        self.addCleanup(p3.stop)
        sync._pair_tries.clear()
        sync._asking.clear()
        sync._pair_status.clear()
        sync._synced.clear()
        sync._restart.clear()
        sync._uploading.clear()
        sync._down.clear()
        sync._up_since.clear()
        occupancy.reset()
        service.last_seen = None
        p_settle = patch("frame.sync.SETTLE", 0)  # a TV back on the network is used straight away
        p_settle.start()
        self.addCleanup(p_settle.stop)
        p_re = patch("frame.sync.RECHECK", 0)  # every sync visits the TV unless a test says otherwise
        p_re.start()
        self.addCleanup(p_re.stop)
        set_state_backend(None)
        self.addCleanup(set_state_backend, None)
        service._last_interval = None
        p4 = patch("frame.sync._spawn", side_effect=lambda fn, *args: fn(*args))  # pair inline
        p4.start()
        self.addCleanup(p4.stop)
        p5 = patch("frame.sync._close_db")
        p5.start()
        self.addCleanup(p5.stop)
        power.reset()
        p6 = patch("frame.power._start", side_effect=lambda fn, *args: fn(*args))  # switch inline
        p6.start()
        self.addCleanup(p6.stop)

    def tv(self, host="192.168.11.138", **kw):
        make_fake_tv(host, **kw)
        return TV.objects.create(name="Living Room", host=host, token="tok")

    def family(self, n=1, **kw):
        return [service.add_photo(jpeg(), FAMILY, **kw) for _ in range(n)]


class StayTests(Base):
    def test_guest_arrival_and_midnight_after_checkout(self):
        self.hub_stay = cur()
        gs = service.evaluate(now=datetime(2026, 11, 26, 18, tzinfo=UTC))
        self.assertEqual((gs.key, gs.guest), ("k1", "Henderson family"))
        service.add_photo(jpeg(), GUEST, stay_obj=gs)
        # The hub drops the stay at checkout; Frame keeps it until midnight (lodge time, UTC-7).
        self.hub_stay = None
        with patch("frame.service.tz", return_value=timezone.get_fixed_timezone(-7 * 60)):
            self.assertIsNotNone(service.evaluate(now=datetime(2026, 11, 30, 6, 59, tzinfo=UTC)))
            self.assertIsNone(service.evaluate(now=datetime(2026, 11, 30, 7, 0, tzinfo=UTC)))
        self.assertFalse(Photo.objects.filter(kind=GUEST).exists())
        self.assertEqual(list(service.storage().listdir("photos")[1]), [])

    def test_an_admin_stay_ends_the_guest_stay(self):
        self.hub_stay = cur()
        gs = service.evaluate()
        service.add_photo(jpeg(), GUEST, stay_obj=gs)
        self.hub_stay = cur(key="o1", admin=True)
        self.assertIsNone(service.evaluate())
        self.assertFalse(Photo.objects.exists())

    def test_back_to_back_stays_purge_the_first(self):
        self.hub_stay = cur()
        first = service.evaluate()
        service.add_photo(jpeg(), GUEST, stay_obj=first)
        self.hub_stay = cur(key="k2", guest="Smiths")
        second = service.evaluate()
        self.assertNotEqual(first.id, second.id)
        self.assertFalse(Photo.objects.filter(stay=first).exists())
        self.assertNotEqual(first.link_secret, second.link_secret)

    def test_admin_ended_stay_stays_ended(self):
        self.hub_stay = cur()
        service.end_stay(service.evaluate())
        self.assertIsNone(service.evaluate())
        self.assertEqual(GuestStay.objects.count(), 1)

    def test_hub_unreachable_keeps_the_stay(self):
        self.hub_stay = cur()
        service.evaluate()
        with patch("frame.stay.current", side_effect=stay.Unavailable("down")):
            self.assertIsNotNone(service.evaluate(now=datetime(2026, 11, 27, tzinfo=UTC)))
            # ...but not past midnight after checkout.
            self.assertIsNone(service.evaluate(now=datetime(2026, 12, 1, tzinfo=UTC)))


class SyncTests(Base):
    def test_tv_shows_on_with_progress_while_photos_go_up(self):
        # A first sync uploads for minutes; the TV mustn't look off meanwhile.
        t = self.tv()
        self.family(3)
        seen = []

        def during():
            row = TV.objects.get(id=t.id)
            seen.append((row.online, sync.uploading(t.id), views._tv_row(row, set())["uploading"]))

        FakeTV.tvs[t.host]["on_upload"] = during
        self.assertTrue(sync.sync_tv(t))
        self.assertEqual([s[0] for s in seen], [True] * 3)
        self.assertEqual([s[1] for s in seen], [{"done": i, "total": 3} for i in range(3)])
        self.assertEqual([s[2] for s in seen], [s[1] for s in seen])
        self.assertIsNone(sync.uploading(t.id))

    def test_resumed_sync_counts_photos_already_on_the_tv(self):
        t = self.tv()
        self.family(2)
        sync.sync_tv(t)
        self.family(1)
        seen = []
        FakeTV.tvs[t.host]["on_upload"] = lambda: seen.append(sync.uploading(t.id))
        sync.sync_tv(t)
        self.assertEqual(seen, [{"done": 2, "total": 3}])

    def test_failed_upload_clears_progress(self):
        t = self.tv()
        self.family(2)

        def boom():
            raise tvlib.TVError("The TV stopped answering")

        FakeTV.tvs[t.host]["on_upload"] = boom
        self.assertFalse(sync.sync_tv(t))
        self.assertIsNone(sync.uploading(t.id))
        t.refresh_from_db()
        self.assertEqual((t.online, t.error), (True, "The TV stopped answering"))

    def lost(self, *modes):
        """A TV with one photo of its own whose next uploads lose their reply as ``modes``."""
        p = patch.object(sync, "LANDED_WAIT", 0)
        p.start()
        self.addCleanup(p.stop)
        t = self.tv()
        FakeTV.tvs[t.host]["lose"] = list(modes)
        return t, FakeTV.tvs[t.host]

    def assertExactlyPlaced(self, t, fake, photos):
        """Every photo is on the TV once, Frame knows each one, and the TV's own photo stays."""
        pl = list(Placement.objects.filter(tv=t).values_list("photo_id", "content_id"))
        self.assertEqual(sorted(p for p, _ in pl), sorted(p.id for p in photos))
        self.assertEqual(sorted(fake["photos"]), sorted(["MY_F0001"] + [c for _, c in pl]))

    def test_photo_the_tv_kept_but_never_confirmed_is_adopted(self):
        t, fake = self.lost(None, "kept", None)
        photos = self.family(3)
        self.assertTrue(sync.sync_tv(t))
        self.assertExactlyPlaced(t, fake, photos)
        self.assertEqual(sum(1 for e in fake["log"] if e[0] == "upload"), 2)  # not sent twice

    def test_photo_that_never_arrived_goes_next_pass(self):
        t, fake = self.lost("dropped")
        photos = self.family(3)
        self.assertFalse(sync.sync_tv(t))  # not cached as synced: the next pass comes right away
        self.assertEqual(Placement.objects.filter(tv=t).count(), 2)
        t.refresh_from_db()
        self.assertEqual(t.error, "")
        self.assertTrue(sync.sync_tv(t))
        self.assertExactlyPlaced(t, fake, photos)

    def test_photos_that_cant_be_told_apart_are_taken_off_and_sent_again(self):
        # The first lost upload lands during the second, which loses its reply too.
        t, fake = self.lost("late", "kept")
        photos = self.family(3)
        sync.sync_tv(t)
        sync.sync_tv(t)
        self.assertExactlyPlaced(t, fake, photos)

    def test_photo_that_lands_after_the_last_upload_is_cleaned_up(self):
        t, fake = self.lost(None, "dropped")
        photos = self.family(2)

        def lands_late(real=FakeTV.my_photos):
            def my_photos(self):
                if self.tv["log"] and self.tv["log"][-1] == ("lost", "MY_F0102"):
                    self.tv["photos"].append("MY_F0102")  # turns up after Frame stopped looking
                    self.tv["log"].append("arrived")
                    return set(self.tv["photos"]) - {"MY_F0102"}
                return real(self)
            return my_photos

        with patch.object(FakeTV, "my_photos", lands_late()):
            self.assertFalse(sync.sync_tv(t))
        self.assertNotIn("MY_F0102", fake["photos"])
        self.assertTrue(sync.sync_tv(t))
        self.assertExactlyPlaced(t, fake, photos)

    def test_tv_that_never_confirms_fails_the_pass_without_leaving_strays(self):
        t, fake = self.lost("dropped", "late", "dropped", None)
        self.family(5)
        self.assertFalse(sync.sync_tv(t))
        t.refresh_from_db()
        self.assertEqual(t.error, "The TV stopped answering")
        self.assertEqual(sum(1 for e in fake["log"] if e[0] == "upload"), 0)
        self.assertEqual(fake["photos"], ["MY_F0001"])  # the late one was taken off

    def test_photo_deleted_mid_sync_is_skipped(self):
        t = self.tv()
        gone, kept = self.family(2)
        service.storage().delete(gone.image_name)
        self.assertTrue(sync.sync_tv(t))
        self.assertEqual(list(Placement.objects.values_list("photo_id", flat=True)), [kept.id])

    def test_family_photos_go_up_and_never_touch_unmanaged(self):
        t = self.tv()
        self.family(2)
        self.assertTrue(sync.sync_tv(t))
        fake = FakeTV.tvs[t.host]
        self.assertIn("MY_F0001", fake["photos"])
        self.assertEqual(len(fake["photos"]), 3)
        t.refresh_from_db()
        self.assertEqual((t.unmanaged, t.error), (1, ""))
        self.assertEqual(fake["slideshow"], (15, True))
        # Second sync only looks.
        fake["log"].clear()
        sync.sync_tv(t)
        self.assertEqual(fake["log"], ["list", "status"])

    def test_guests_arriving_delete_family_photos_before_uploading(self):
        t = self.tv()
        self.family(2)
        sync.sync_tv(t)
        fake = FakeTV.tvs[t.host]
        fake["current"] = Placement.objects.first().content_id
        family_ids = set(Placement.objects.values_list("content_id", flat=True))
        self.hub_stay = cur()
        gs = service.evaluate()
        service.add_photo(jpeg(), GUEST, stay_obj=gs)
        fake["log"].clear()
        sync.sync_tv(t, gs)
        kinds = [e[0] for e in fake["log"] if isinstance(e, tuple)]
        self.assertEqual(kinds[0], "delete")
        self.assertEqual(set(fake["log"][1][1]), family_ids)
        self.assertLess(kinds.index("delete"), kinds.index("upload"))
        self.assertFalse(family_ids & set(fake["photos"]))
        self.assertIn("MY_F0001", fake["photos"])
        self.assertNotIn(fake["current"], family_ids)

    def test_no_guest_photos_means_slideshow_off_and_no_family(self):
        t = self.tv()
        self.family(1)
        sync.sync_tv(t)
        self.hub_stay = cur()
        gs = service.evaluate()
        sync.sync_tv(t, gs)
        fake = FakeTV.tvs[t.host]
        self.assertEqual(fake["photos"], ["MY_F0001"])
        self.assertEqual(fake["slideshow"], (0, False))

    def test_targets(self):
        self.tv("10.0.0.1")
        b = self.tv("10.0.0.2")
        p = service.add_photo(jpeg(), FAMILY, tv_ids=[str(b.id)])
        sync.sync_all()
        self.assertEqual(len(FakeTV.tvs["10.0.0.1"]["photos"]), 1)
        self.assertEqual(len(FakeTV.tvs["10.0.0.2"]["photos"]), 2)
        service.set_targets(p, None)
        sync.sync_all()
        self.assertEqual(len(FakeTV.tvs["10.0.0.1"]["photos"]), 2)

    def test_photo_deleted_on_the_tv_stays_off_that_tv(self):
        """Deleting one of Frame's photos with the remote must not make Frame send it back."""
        a, b = self.tv("10.0.0.1"), self.tv("10.0.0.2")
        p, q = self.family(2)
        sync.sync_all()
        cid = Placement.objects.get(tv=a, photo=p).content_id
        FakeTV.tvs[a.host]["photos"].remove(cid)  # deleted on the TV
        sync.sync_all()
        sync.sync_all()
        self.assertNotIn(cid, FakeTV.tvs[a.host]["photos"])
        self.assertEqual(len(FakeTV.tvs[a.host]["photos"]), 2)  # q + the TV's own photo
        self.assertEqual(len(FakeTV.tvs[b.host]["photos"]), 3)  # still on the other TV
        p.refresh_from_db()
        self.assertFalse(p.all_tvs)
        self.assertEqual(list(p.tvs.all()), [b])
        service.set_targets(p, None)  # put back on every TV from the app
        sync.sync_all()
        self.assertEqual(len(FakeTV.tvs[a.host]["photos"]), 3)

    def test_photos_sent_before_framing_are_sent_again(self):
        """Photos uploaded by older versions (maybe with a matte) are replaced by framed ones."""
        t = self.tv(photos=("MY_F0001", "MY_F0050"), current="MY_F0050")
        old, = self.family(1)
        Placement.objects.create(photo=old, tv=t, content_id="MY_F0050")  # framed=False
        sync.sync_tv(t)
        fake = FakeTV.tvs[t.host]
        self.assertNotIn("MY_F0050", fake["photos"])
        pl = Placement.objects.get(tv=t)
        self.assertTrue(pl.framed)
        self.assertIn(pl.content_id, fake["photos"])
        self.assertEqual(fake["current"], pl.content_id)
        fake["log"].clear()
        sync.sync_tv(t)
        self.assertEqual(fake["log"], ["list", "status"])

    def test_reset_tv_gets_everything_back(self):
        t = self.tv()
        self.family(3)
        sync.sync_tv(t)
        fake = FakeTV.tvs[t.host]
        fake["photos"] = ["MY_F0001"]  # every Frame photo gone at once: a reset, not a choice
        sync.sync_tv(t)
        self.assertEqual(len(fake["photos"]), 4)
        self.assertTrue(all(p.all_tvs for p in Photo.objects.all()))

    def test_new_token_from_the_tv_is_saved(self):
        """After Allow the TV can hand out a new token; using the old one makes it ask again."""
        t = self.tv()
        self.family(1)

        class Rotating(FakeTV):
            new_token = "tok-2"
        tvlib.set_factory(Rotating)
        sync.sync_tv(t)
        t.refresh_from_db()
        self.assertEqual(t.token, "tok-2")

    def test_deleted_photo_comes_off(self):
        t = self.tv()
        (p,) = self.family(1)
        sync.sync_tv(t)
        service.delete_photos(Photo.objects.filter(id=p.id))
        sync.sync_tv(t)
        self.assertEqual(FakeTV.tvs[t.host]["photos"], ["MY_F0001"])
        self.assertFalse(Placement.objects.exists())

    def test_new_photo_goes_on_screen_right_away(self):
        t = self.tv()
        self.family(1)
        sync.sync_tv(t)
        fake = FakeTV.tvs[t.host]
        fake["current"] = "MY_F0001"  # the slideshow moved on to their own photo
        (p,) = self.family(1)
        sync.sync_tv(t)
        self.assertEqual(fake["current"], Placement.objects.get(photo=p).content_id)
        # Nothing new: the slideshow is left alone.
        fake["current"] = "MY_F0001"
        sync.sync_tv(t)
        self.assertEqual(fake["current"], "MY_F0001")

    def test_off_or_unpaired_tv(self):
        off = TV.objects.create(name="Off", host="10.9.9.9", token="tok")
        self.assertFalse(sync.sync_tv(off))
        off.refresh_from_db()
        self.assertFalse(off.online)
        make_fake_tv("10.0.0.5")
        new = TV.objects.create(name="New", host="10.0.0.5")
        self.assertFalse(sync.sync_tv(new))
        new.refresh_from_db()
        # Frame asked the TV to let it in (someone pressed Allow), and doesn't nag it again soon.
        self.assertEqual((new.token, new.error), ("tok-10.0.0.5", ""))
        self.assertFalse(sync.maybe_pair(new))

    def test_slideshow_is_sent_again_after_showing_a_new_photo(self):
        """Picking a photo can stop the TV's slideshow, so it must be restarted every time."""
        t = self.tv()
        self.family(1)
        sync.sync_tv(t)
        fake = FakeTV.tvs[t.host]
        fake["log"].clear()
        self.family(1)
        sync.sync_tv(t)
        kinds = [e[0] if isinstance(e, tuple) else e for e in fake["log"]]
        self.assertLess(kinds.index("show"), kinds.index("slideshow"))
        self.assertEqual(fake["slideshow"], (15, True))

    def test_start_slideshow_button(self):
        """The TV sat in the Art Store with the slideshow already set and Art Mode reporting off
        (seen at Sun Peaks): the button sends the slideshow again, even on an unchanged TV."""
        t = self.tv()
        self.family(2)
        sync.sync_tv(t)
        fake = FakeTV.tvs[t.host]
        fake["log"].clear()
        sync.sync_tv(t)
        self.assertNotIn("show", [e[0] for e in fake["log"] if isinstance(e, tuple)])  # nothing to do
        fake["art"] = False  # browsing the Art Store
        sync.restart_slideshows()
        sync.sync_tv(t)
        self.assertEqual([e for e in fake["log"] if isinstance(e, tuple)], [("slideshow", 15, True)])
        fake["log"].clear()
        sync.sync_tv(t)  # done once, not on every pass
        self.assertEqual([e for e in fake["log"] if isinstance(e, tuple)], [])

    def test_slideshow_the_tv_lost_is_restored(self):
        """A reboot (or someone in the TV's menus) turns the slideshow off; the next visit puts it back."""
        t = self.tv()
        self.family(2)
        sync.sync_tv(t)
        fake = FakeTV.tvs[t.host]
        fake["slideshow"] = None
        sync.sync_tv(t)
        self.assertEqual(fake["slideshow"], (15, True))
        fake["slideshow"] = (60, False)
        sync.sync_tv(t)
        self.assertEqual(fake["slideshow"], (15, True))

    def test_interval_change_reaches_the_tv(self):
        t = self.tv()
        self.family(2)
        sync.sync_tv(t)
        service.set_interval("3")
        sync.sync_tv(t)
        self.assertEqual(FakeTV.tvs[t.host]["slideshow"], (3, True))

    def test_unchanged_tv_is_not_visited_every_minute(self):
        """Every visit opens a connection the TV has to handle; leave it be when nothing changed."""
        t = self.tv()
        self.family(1)
        with patch("frame.sync.RECHECK", 600):
            sync.sync_tv(t)
            fake = FakeTV.tvs[t.host]
            fake["log"].clear()
            self.assertTrue(sync.sync_tv(t))
            self.assertEqual(fake["log"], [])
            self.family(1)  # something changed: visit now
            sync.sync_tv(t)
            self.assertIn("list", fake["log"])
            fake["log"].clear()
            service.set_interval("60")
            sync.sync_tv(t)
            self.assertEqual(fake["slideshow"], (60, True))
            # Turned off (or the power cut): everything is checked when it's back.
            fake["log"].clear()
            saved = FakeTV.tvs.pop(t.host)
            sync.sync_tv(t)
            FakeTV.tvs[t.host] = saved
            sync.sync_tv(t)
            self.assertIn("status", fake["log"])

    def test_tv_error_is_recorded(self):
        t = self.tv()
        FakeTV.tvs[t.host]["fail"] = "socket closed"
        self.assertFalse(sync.sync_tv(t))
        t.refresh_from_db()
        self.assertEqual(t.error, "socket closed")


class PrivacyTests(Base):
    """Family photos are for admins only; guests see only their own stay's photos."""

    def setUp(self):
        super().setUp()
        self.admin = get_user_model().objects.create_user("stefan", password="x", is_staff=True)
        self.c = Client()
        (self.fam,) = self.family(1)
        self.hub_stay = cur()
        self.gs = service.evaluate()
        self.guest_photo = service.add_photo(jpeg(), GUEST, stay_obj=self.gs)

    def state(self, url=None):
        return self.c.get(url or reverse("frame_state")).json()

    def test_hub_guest_never_sees_family(self):
        s = self.state()
        self.assertEqual(s["role"], "guest")
        self.assertEqual([p["id"] for p in s["photos"]], [self.guest_photo.id])
        self.assertEqual(self.c.get(reverse("frame_thumb", args=[self.fam.id])).status_code, 404)
        self.assertEqual(self.c.get(reverse("frame_thumb", args=[self.guest_photo.id])).status_code, 200)
        self.assertEqual(self.c.get(reverse("frame_image", args=[self.fam.id])).status_code, 404)
        r = self.c.get(s["photos"][0]["image"])
        self.assertEqual((r.status_code, r["Content-Type"]), (200, "image/jpeg"))
        r = self.c.post(reverse("frame_photo", args=[self.fam.id]), json.dumps({"op": "delete"}),
                        content_type="application/json")
        self.assertEqual(r.status_code, 404)
        self.assertTrue(Photo.objects.filter(id=self.fam.id).exists())
        self.assertNotIn("host", s["tvs"][0] if s["tvs"] else {})

    def test_unpaired_tv_is_not_in_the_app(self):
        living = self.tv()
        office = TV.objects.create(name="Office television", host="192.168.10.124", uid="uuid-o")
        self.assertEqual([t["id"] for t in self.state()["tvs"]], [living.id])
        with self.assertRaises(service.Invalid):
            service.add_photo(jpeg(), FAMILY, tv_ids=[office.id])
        office.token = "tok"
        office.save()
        self.assertEqual(sorted(t["id"] for t in self.state()["tvs"]), [living.id, office.id])

    def test_tvs_with_the_power_cut(self):
        """Between stays the TVs have no power: nothing answers, nothing breaks, nothing is forgotten."""
        living = self.tv()
        sync.sync_all()
        self.assertTrue(Placement.objects.filter(tv=living).exists())
        FakeTV.tvs.clear()
        with patch("frame.discovery.local_subnet", return_value=__import__("ipaddress").ip_network("192.168.11.0/30")):
            self.assertEqual(discovery.discover(), [])
        sync.sync_all()
        living.refresh_from_db()
        self.assertEqual((living.token, living.online), ("tok", False))
        self.assertTrue(Placement.objects.filter(tv=living).exists())
        s = self.state()
        self.assertEqual([(t["id"], t["online"]) for t in s["tvs"]], [(living.id, False)])
        f = io.BytesIO(jpeg())
        f.name = "x.jpg"
        self.assertEqual(self.c.post(reverse("frame_upload"), {"photo": f, "tvs": "all"}).status_code, 200)

    def test_nobody_sees_anything_without_a_stay(self):
        service.end_stay(self.gs)
        s = self.state()
        self.assertIsNone(s["role"])
        self.assertEqual(s["photos"], [])
        self.assertEqual(self.c.get(reverse("frame_thumb", args=[self.fam.id])).status_code, 404)
        self.assertEqual(self.c.get(reverse("frame_image", args=[self.fam.id])).status_code, 404)
        r = self.c.post(reverse("frame_upload"), {"photo": io.BytesIO(jpeg())})
        self.assertEqual(r.status_code, 403)

    def test_guest_link(self):
        url = reverse("frame_guest_state", args=[self.gs.link_secret])
        s = self.state(url)
        self.assertEqual([p["id"] for p in s["photos"]], [self.guest_photo.id])
        self.assertNotIn("link", s["stay"])
        self.assertEqual(self.c.get(reverse("frame_guest_thumb", args=[self.gs.link_secret, self.fam.id])).status_code, 404)
        self.assertEqual(self.c.get(reverse("frame_guest_image", args=[self.gs.link_secret, self.fam.id])).status_code, 404)
        f = io.BytesIO(jpeg())
        f.name = "x.jpg"
        r = self.c.post(reverse("frame_guest_upload", args=[self.gs.link_secret]), {"photo": f, "tvs": "all"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(Photo.objects.get(id=r.json()["photo"]["id"]).kind, GUEST)

    def test_link_dies_with_the_stay(self):
        secret = self.gs.link_secret
        service.end_stay(self.gs)
        r = self.c.get(reverse("frame_guest", args=[secret]))
        self.assertEqual(r.status_code, 404)
        self.assertContains(r, "Thanks for staying", status_code=404)
        self.assertEqual(self.c.get(reverse("frame_guest_state", args=[secret])).status_code, 404)
        self.assertEqual(self.c.get(reverse("frame_guest", args=["nope"])).status_code, 404)

    def test_guest_uploads_off(self):
        with patch("frame.service.guest_uploads_on", return_value=False):
            self.assertIsNone(self.state()["role"])
            self.assertEqual(self.c.get(reverse("frame_guest_state", args=[self.gs.link_secret])).status_code, 404)

    def test_admin_sees_all(self):
        self.c.force_login(self.admin)
        s = self.state()
        self.assertEqual(s["role"], "admin")
        self.assertEqual({p["id"] for p in s["photos"]}, {self.fam.id, self.guest_photo.id})
        self.assertEqual(self.c.get(reverse("frame_qr") + "?for=family").status_code, 200)

    def test_non_admin_cant_end_stay(self):
        r = self.c.post(reverse("frame_stay"), json.dumps({"op": "end"}), content_type="application/json")
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.c.get(reverse("frame_qr") + "?for=family").status_code, 404)

    def test_family_link(self):
        token = signing.dumps({"f": 1}, salt=views.FAMILY_SALT, compress=False)
        s = self.state(reverse("frame_guest_state", args=[token]))
        self.assertEqual([p["id"] for p in s["photos"]], [self.fam.id])
        with patch("django.core.signing.time.time", return_value=__import__("time").time() + views.FAMILY_LINK_AGE + 5):
            self.assertEqual(self.c.get(reverse("frame_guest_state", args=[token])).status_code, 404)
        forged = token[:-2] + ("AA" if not token.endswith("AA") else "BB")
        self.assertEqual(self.c.get(reverse("frame_guest_state", args=[forged])).status_code, 404)

    def test_admin_ends_stay(self):
        self.c.force_login(self.admin)
        r = self.c.post(reverse("frame_stay"), json.dumps({"op": "end"}), content_type="application/json")
        self.assertEqual(r.status_code, 200)
        self.assertFalse(Photo.objects.filter(kind=GUEST).exists())


class DiscoveryTests(Base):
    """TVs are found on the network; admins exclude them in the hub's Settings, not in the app."""

    def found(self, host, uid=None, name="Office television"):
        return {"uid": uid or "uuid-" + host, "host": host, "name": name, "model": "QN65LS03", "frame": True}

    def test_new_tv_is_added_and_a_moved_tv_keeps_its_row(self):
        (t,) = discovery.remember([self.found("192.168.10.124")])
        self.assertEqual((t.uid, t.name, t.token), ("uuid-192.168.10.124", "Office television", ""))
        self.assertEqual(discovery.remember([self.found("192.168.10.150", uid=t.uid)]), [])
        t.refresh_from_db()
        self.assertEqual(t.host, "192.168.10.150")
        self.assertEqual(TV.objects.count(), 1)

    def test_tv_added_before_discovery_gets_its_uid(self):
        old = self.tv("192.168.11.138")
        self.assertEqual(discovery.remember([self.found("192.168.11.138", name="Living Room Television")]), [])
        old.refresh_from_db()
        self.assertEqual((old.uid, old.name, old.token), ("uuid-192.168.11.138", "Living Room", "tok"))

    def test_another_tv_taking_an_address(self):
        a = self.tv("10.0.0.5")
        a.uid = "uuid-a"
        a.save()
        (b,) = discovery.remember([self.found("10.0.0.5", uid="uuid-b")])
        a.refresh_from_db()
        self.assertTrue(a.host.startswith(discovery.MOVED))
        self.assertEqual(b.host, "10.0.0.5")
        sync.sync_all()  # the moved TV isn't contacted

    def test_scan_sweeps_subnets_and_known_tvs(self):
        self.tv("192.168.11.138")
        frames = {"192.168.10.124", "192.168.11.138"}
        with patch("frame.discovery._open", side_effect=lambda h: h in frames | {"192.168.10.9"}), \
                patch("frame.tv.describe", side_effect=lambda h: {"uid": "uuid-" + h, "name": h, "model": "",
                                                                  "frame": h in frames, "on": True}):
            got = discovery.scan(discovery.parse_subnets("192.168.10.0/24"))
        self.assertEqual({d["host"] for d in got}, frames)

    def test_parse_subnets(self):
        nets = discovery.parse_subnets("192.168.11.0/24, 10.0.0.7/24 nonsense 10.0.0.0/8 fe80::/64")
        self.assertEqual([str(n) for n in nets], ["192.168.11.0/24", "10.0.0.0/24"])
        self.settings["scan_subnets"] = "192.168.11.0/24"
        with patch("frame.discovery.local_subnet", return_value=__import__("ipaddress").ip_network("192.168.10.0/24")):
            self.assertEqual([str(n) for n in discovery.subnets()], ["192.168.10.0/24", "192.168.11.0/24"])

    def test_excluded_tv_is_emptied_not_paired_and_hidden(self):
        living, office = self.tv("192.168.11.138"), self.tv("192.168.10.124")
        office.uid = "uuid-office"
        office.save()
        self.family(2)
        sync.sync_all()
        self.assertEqual(len(FakeTV.tvs[office.host]["photos"]), 3)
        self.settings["skip_tvs"] = '["uuid-office"]'
        self.assertEqual([t.id for t in discovery.enabled_tvs()], [living.id])
        sync.sync_all()
        self.assertEqual(FakeTV.tvs[office.host]["photos"], ["MY_F0001"])  # only the TV's own photo
        self.assertFalse(Placement.objects.filter(tv=office).exists())
        self.assertEqual(len(FakeTV.tvs[living.host]["photos"]), 3)
        with self.assertRaises(service.Invalid):
            service.add_photo(jpeg(), FAMILY, tv_ids=[office.id])
        # An excluded TV that isn't paired is never asked to pair.
        make_fake_tv("10.0.0.9")
        TV.objects.create(name="Basement", host="10.0.0.9", uid="uuid-basement")
        self.settings["skip_tvs"] = '["uuid-office", "uuid-basement"]'
        sync.sync_all()
        self.assertEqual(TV.objects.get(uid="uuid-basement").token, "")

    def test_settings_choices(self):
        self.tv("192.168.11.138")
        TV.objects.create(name="Office television", host="192.168.10.124", uid="uuid-o")
        self.assertEqual(discovery.tv_choices(), [
            ("host:192.168.11.138", "Living Room \u00b7 192.168.11.138"),
            ("uuid-o", "Office television \u00b7 192.168.10.124 \u00b7 not paired yet"),
        ])

    def test_worker_discovers_on_its_schedule(self):
        worker._last_discover = None
        with patch("frame.discovery.discover") as d, patch("frame.sync.sync_all"):
            worker.tick()
            worker.tick()
        self.assertEqual(d.call_count, 1)


class ImageTests(SimpleTestCase):
    def test_big_landscape_shrinks_to_4k(self):
        big, thumb, w, h = images.prepare(jpeg(6000, 4000))
        self.assertEqual((w, h), (3240, 2160))
        self.assertEqual(Image.open(io.BytesIO(big)).size, (3240, 2160))
        self.assertLessEqual(max(Image.open(io.BytesIO(thumb)).size), 480)

    def test_portrait_and_exif(self):
        _, _, w, h = images.prepare(jpeg(4000, 3000, exif_rotate=True))
        self.assertEqual((w, h), (2160, 2880))

    def test_small_png_kept(self):
        out = io.BytesIO()
        Image.new("RGBA", (300, 200)).save(out, "PNG")
        self.assertEqual(images.prepare(out.getvalue())[2:], (300, 200))

    def test_garbage(self):
        with self.assertRaises(images.BadImage):
            images.prepare(b"not a photo")

    def test_heic_from_an_iphone(self):
        """The upload pages accept HEIC (so iOS doesn't convert first): the hub must read it."""
        out = io.BytesIO()
        Image.new("RGB", (4032, 3024), (30, 120, 200)).save(out, "HEIF")
        big, thumb, w, h = images.prepare(out.getvalue())
        self.assertEqual((w, h), (2880, 2160))
        self.assertEqual(Image.open(io.BytesIO(big)).format, "JPEG")
        self.assertEqual(Image.open(io.BytesIO(images.for_tv(big))).size, images.TV_SIZE)

    def test_upload_pages_accept_heic(self):
        for name in ("index.html", "guest.html"):
            html = (ROOT / "templates" / "frame" / name).read_text()
            self.assertIn('accept="image/*,image/heic,image/heif,.heic,.heif"', html, name)

    def test_for_tv_frames_portrait_with_blurred_sides(self):
        out = images.for_tv(jpeg(1080, 1440, color=(200, 100, 50)))
        img = Image.open(io.BytesIO(out))
        self.assertEqual(img.size, images.TV_SIZE)
        self.assertEqual(img.format, "JPEG")
        mid, side = img.getpixel((1920, 1080)), img.getpixel((50, 1080))
        self.assertTrue(all(abs(a - b) < 12 for a, b in zip(mid, (200, 100, 50))), mid)
        self.assertLess(sum(side), sum(mid) * 0.75)  # darkened copy, not black bars or the photo
        self.assertGreater(sum(side), 60)

    def test_for_tv_fills_the_panel_with_16_9_and_small_photos(self):
        for size in ((3840, 2160), (1672, 941), (300, 200)):
            img = Image.open(io.BytesIO(images.for_tv(jpeg(*size))))
            self.assertEqual(img.size, images.TV_SIZE, size)


class IntervalTests(Base):
    """Anyone using the app may change how often the TVs change photo."""

    def setUp(self):
        super().setUp()
        self.admin = get_user_model().objects.create_user("stefan", password="x", is_staff=True)
        self.c = Client()

    def post(self, url, *value, **body):
        data = body or {"interval": value[0]}
        return self.c.post(url, json.dumps(data), content_type="application/json")

    def test_default_and_old_hub_setting_carried_over(self):
        self.assertEqual(service.interval(), "15")
        service._last_interval = None
        self.settings["interval"] = "60"  # set in hub Settings before b6
        self.assertEqual(service.interval(), "60")
        self.settings["interval"] = "3"
        self.assertEqual(service.interval(), "60")  # copied once; the app owns it now

    def test_guest_changes_it(self):
        self.hub_stay = cur()
        gs = service.evaluate()
        s = self.c.get(reverse("frame_state")).json()
        self.assertEqual((s["role"], s["interval"]), ("guest", "15"))
        self.assertIn(["3", "3 minutes"], s["intervals"])
        self.assertEqual(self.post(reverse("frame_interval"), "3").status_code, 200)
        self.assertEqual(service.interval(), "3")
        self.assertEqual(self.post(reverse("frame_guest_interval", args=[gs.link_secret]), "60").status_code, 200)
        self.assertEqual(service.interval(), "60")

    def test_family_link_and_admin_change_it(self):
        token = signing.dumps({"f": 1}, salt=views.FAMILY_SALT, compress=False)
        self.assertEqual(self.post(reverse("frame_guest_interval", args=[token]), "720").status_code, 200)
        self.assertEqual(service.interval(), "720")
        self.c.force_login(self.admin)
        self.assertEqual(self.post(reverse("frame_interval"), "1440").status_code, 200)
        self.assertEqual(self.c.get(reverse("frame_state")).json()["interval"], "1440")

    def test_anyone_using_the_app_can_start_a_tvs_slideshow(self):
        """Each TV has its own play button; it restarts that TV only."""
        tv = TV.objects.create(name="Living Room", host="10.0.0.9", token="tok")
        other = TV.objects.create(name="Office", host="10.0.0.10", token="tok")
        unpaired = TV.objects.create(name="Basement", host="10.0.0.11")
        url = reverse("frame_restart")
        with patch("frame.worker.poke") as poke:
            self.assertEqual(self.post(url, tv=tv.id).status_code, 403)  # wall screen
            self.hub_stay = cur()
            gs = service.evaluate()
            self.assertEqual(self.post(url, tv=tv.id).status_code, 200)
            self.assertEqual(sync._restart, {tv.id})
            self.assertEqual(self.post(reverse("frame_guest_restart", args=[gs.link_secret]), tv=other.id).status_code, 200)
            self.assertEqual(self.post(reverse("frame_guest_restart", args=["nope"]), tv=tv.id).status_code, 404)
            self.assertEqual(self.post(url, tv=unpaired.id).status_code, 404)
            self.assertEqual(self.post(url, tv=999).status_code, 404)
            for bad in ("1", True, [1]):
                self.assertEqual(self.post(url, tv=bad).status_code, 400)
        self.assertEqual(poke.call_count, 2)
        self.assertEqual(sync._restart, {tv.id, other.id})

    def test_bad_values_and_nobody_signed_in(self):
        self.c.force_login(self.admin)
        for bad in ("7", "", None, "15; drop"):
            self.assertEqual(self.post(reverse("frame_interval"), bad).status_code, 400)
        self.assertEqual(service.interval(), "15")
        self.c.logout()  # wall screen, no stay: no role
        self.assertEqual(self.post(reverse("frame_interval"), "3").status_code, 403)
        self.assertNotIn("interval", self.c.get(reverse("frame_state")).json())
        self.assertEqual(self.post(reverse("frame_guest_interval", args=["nope"]), "3").status_code, 404)


class PowerTests(Base):
    """The power button: off means standby; Frame wakes a TV it saw asleep."""

    def setUp(self):
        super().setUp()
        self.admin = get_user_model().objects.create_user("stefan", password="x", is_staff=True)
        self.c = Client()
        self.lr = self.tv()
        p = patch("frame.service.wake_worker")
        p.start()
        self.addCleanup(p.stop)

    def post(self, url, **body):
        return self.c.post(url, json.dumps(body), content_type="application/json")

    def row(self, tv_id):
        return next(t for t in self.c.get(reverse("frame_state")).json()["tvs"] if t["id"] == tv_id)

    def test_guest_turns_a_tv_off_and_back_on(self):
        TV.objects.filter(id=self.lr.id).update(online=True, ip_token="ip-tok", mac="00:11:22:33:44:55")
        url = reverse("frame_power")
        with patch("frame.tv.power_off") as off, patch("frame.tv.power_on") as on:
            self.assertEqual(self.post(url, tv=self.lr.id, on=False).status_code, 403)  # wall screen, no stay
            self.hub_stay = cur()
            gs = service.evaluate()
            self.assertEqual(self.post(url, tv=self.lr.id, on=False).status_code, 200)
            off.assert_called_once_with(self.lr.host, "tok", "ip-tok")
            self.lr.refresh_from_db()
            self.assertEqual((self.lr.online, self.lr.asleep), (False, True))
            self.assertEqual(self.row(self.lr.id)["power"], "standby")
            g = reverse("frame_guest_power", args=[gs.link_secret])
            self.assertEqual(self.post(g, tv=self.lr.id, on=True).status_code, 200)
            on.assert_called_once_with(self.lr.host, "tok", "ip-tok", "00:11:22:33:44:55")
            self.assertEqual(self.post(reverse("frame_guest_power", args=["nope"]), tv=self.lr.id, on=True).status_code, 404)
        self.lr.refresh_from_db()
        self.assertEqual((self.lr.online, self.lr.asleep), (True, False))
        r = self.row(self.lr.id)
        self.assertEqual((r["power"], r["can_power"], r["powering"], r["power_error"]), ("on", True, None, ""))
        for bad in ({"tv": self.lr.id}, {"tv": True, "on": True}, {"tv": str(self.lr.id), "on": True},
                    {"tv": self.lr.id, "on": "yes"}):
            self.assertEqual(self.post(url, **bad).status_code, 400, bad)
        self.assertEqual(self.post(url, tv=999, on=True).status_code, 404)

    def test_unreachable_tv_is_greyed_out_unless_frame_saw_it_asleep(self):
        self.hub_stay = cur()
        service.evaluate()
        TV.objects.filter(id=self.lr.id).update(online=False, asleep=False)
        self.assertEqual((self.row(self.lr.id)["power"], self.row(self.lr.id)["can_power"]), ("offline", False))
        with patch("frame.tv.power_on") as on:
            self.assertEqual(self.post(reverse("frame_power"), tv=self.lr.id, on=True).status_code, 409)
        on.assert_not_called()
        TV.objects.filter(id=self.lr.id).update(asleep=True)
        self.assertEqual((self.row(self.lr.id)["power"], self.row(self.lr.id)["can_power"]), ("standby", True))

    def test_a_failure_shows_under_the_tv(self):
        self.hub_stay = cur()
        service.evaluate()
        TV.objects.filter(id=self.lr.id).update(online=False, asleep=True)
        with patch("frame.tv.power_on", side_effect=tvlib.TVError("The TV didn't turn on")):
            self.assertEqual(self.post(reverse("frame_power"), tv=self.lr.id, on=True).status_code, 200)
        r = self.row(self.lr.id)
        self.assertEqual((r["power_error"], r["powering"], r["power"]), ("The TV didn't turn on", None, "standby"))

    def test_a_stale_ip_token_falls_back_to_the_power_key(self):
        TV.objects.filter(id=self.lr.id).update(online=True, ip_token="old")
        self.lr.refresh_from_db()
        calls = []

        def off(host, token, ip_token):
            calls.append(ip_token)
            if ip_token:
                raise tvlib.NotPaired("stale")
        with patch("frame.tv.power_off", side_effect=off):
            self.assertTrue(power.request(self.lr, False))
        self.assertEqual(calls, ["old", ""])
        self.lr.refresh_from_db()
        self.assertEqual((self.lr.ip_token, self.lr.asleep), ("", True))

    def test_sync_notes_standby_and_the_mac(self):
        desc = {"uid": "u", "name": "Living Room", "model": "QN55", "frame": True, "on": False,
                "mac": "4c:57:39:07:43:a7"}
        TV.objects.filter(id=self.lr.id).update(online=True)
        self.lr.refresh_from_db()
        with patch("frame.tv.describe", return_value=desc):
            sync.sync_tv(self.lr)
        self.lr.refresh_from_db()
        self.assertEqual((self.lr.online, self.lr.asleep, self.lr.mac), (False, True, "4c:57:39:07:43:a7"))
        with patch("frame.tv.describe", side_effect=tvlib.Offline("gone")):
            sync.sync_tv(self.lr)  # a TV asleep a while drops off the network: still wakeable
        self.lr.refresh_from_db()
        self.assertEqual((self.lr.online, self.lr.asleep), (False, True))
        with patch("frame.tv.describe", return_value={**desc, "on": True}):
            sync.sync_tv(self.lr)
        self.lr.refresh_from_db()
        self.assertEqual((self.lr.online, self.lr.asleep), (True, False))

    def test_admin_sets_up_power_control(self):
        url = reverse("frame_tv_power_pair", args=[self.lr.id])
        self.assertEqual(self.c.post(url).status_code, 403)
        self.c.force_login(self.admin)
        r = self.c.get(reverse("frame_tvs"))
        self.assertContains(r, "IP Remote")
        for exc, state in ((tvlib.PairTimeout("slow"), "timeout"), (tvlib.PairDenied("no"), "denied"),
                           (tvlib.Offline("refused"), "offline")):
            power.reset()
            with patch("frame.tv.ip_pair", side_effect=exc):
                row = next(t for t in self.c.post(url).json()["tvs"] if t["id"] == self.lr.id)
            self.assertEqual((row["ip_pair"]["state"], row["ip_paired"]), (state, False))
        power.reset()
        with patch("frame.tv.ip_pair", return_value="ip-tok"):
            row = next(t for t in self.c.post(url).json()["tvs"] if t["id"] == self.lr.id)
        self.assertEqual((row["ip_pair"]["state"], row["ip_paired"]), ("paired", True))
        self.lr.refresh_from_db()
        self.assertEqual(self.lr.ip_token, "ip-tok")


class IpControlTests(SimpleTestCase):
    """The TV side of power: Samsung IP Control on port 1516."""

    def rpc(self, replies):
        sent = []

        class Conn:
            def __init__(self, host, port, timeout=None, context=None):
                self.port = port

            def request(self, method, path, body, headers):
                sent.append(json.loads(body))
                self.body = body

            def getresponse(self):
                r = replies.pop(0)
                if isinstance(r, BaseException):
                    raise r

                class Resp:
                    status = 200

                    def read(self):
                        return json.dumps(r).encode()
                return Resp()

            def close(self):
                pass
        return sent, patch("http.client.HTTPSConnection", Conn)

    def test_no_empty_params(self):
        """The TV answers HTTP 400 to ``"params": {}``."""
        sent, p = self.rpc([{"result": {"AccessToken": "t" * 49}}])
        with p:
            self.assertEqual(tvlib.ip_pair("10.0.0.9"), "t" * 49)
        self.assertNotIn("params", sent[0])
        self.assertEqual(sent[0]["method"], "createAccessToken")

    def test_pairing_outcomes(self):
        sent, p = self.rpc([TimeoutError("timed out"), {"error": {"code": -1, "message": "no"}},
                            ConnectionRefusedError("refused")])
        with p:
            self.assertRaises(tvlib.PairTimeout, tvlib.ip_pair, "h")
            self.assertRaises(tvlib.PairDenied, tvlib.ip_pair, "h")
            self.assertRaises(tvlib.Offline, tvlib.ip_pair, "h")  # IP Remote off

    def test_power_replies(self):
        sent, p = self.rpc([{"jsonrpc": "2.0", "id": 1, "error": {"code": -32002, "message": "Server error"}},
                            {"code": -32700, "message": "Parse error"},
                            {"error": {"code": -32002, "message": "Server error"}}])
        with p:
            tvlib._ip_power("h", "tok", "powerOn")  # what it always says, even when it works
            self.assertRaises(tvlib.NotPaired, tvlib._ip_power, "h", "stale", "powerOff")
            self.assertRaises(tvlib.TVError, tvlib._ip_power, "h", "tok", "powerOff")
        self.assertEqual(sent[0]["params"], {"AccessToken": "tok", "power": "powerOn"})

    def test_power_on_wakes_a_tv_that_dropped_off_the_network(self):
        with patch("frame.tv._state", side_effect=[None, False]), \
                patch("frame.tv._wait", side_effect=[False, True]), \
                patch("frame.tv.wake_on_lan") as wol, patch("frame.tv._ip_power") as ip:
            tvlib.power_on("10.0.0.9", "tok", "ip", "00:7d:3b:0a:bc:8f")
        wol.assert_called_once_with("10.0.0.9", "00:7d:3b:0a:bc:8f")
        ip.assert_called_once_with("10.0.0.9", "ip", "powerOn")

    def test_power_off_of_an_unreachable_tv_says_so(self):
        with patch("frame.tv._state", return_value=None):
            self.assertRaises(tvlib.Offline, tvlib.power_off, "h", "tok", "ip")
        with patch("frame.tv._state", return_value=False), patch("frame.tv._ip_power") as ip:
            tvlib.power_off("h", "tok", "ip")  # already in standby
        ip.assert_not_called()

    def test_wake_on_lan_packet(self):
        with patch("socket.socket") as sock:
            tvlib.wake_on_lan("192.168.10.174", "00:7d:3b:0a:bc:8f")
        s = sock.return_value.__enter__.return_value
        packet, (target, port) = s.sendto.call_args_list[-1][0]
        self.assertEqual((target, port, len(packet)), ("192.168.10.255", 9, 102))
        self.assertEqual(packet[6:12], bytes.fromhex("007d3b0abc8f"))


class PairingTests(Base):
    """The TVs page: an admin pairs a TV and is told what went wrong."""

    def setUp(self):
        super().setUp()
        self.admin = get_user_model().objects.create_user("stefan", password="x", is_staff=True)
        self.c = Client()
        make_fake_tv("192.168.10.124")
        self.office = TV.objects.create(name="Office television", host="192.168.10.124", uid="uuid-o")

    def pair(self, pairer):
        tvlib.set_factory(FakeTV, pairer=pairer)
        self.c.force_login(self.admin)
        return self.c.post(reverse("frame_tv_pair", args=[self.office.id]))

    def office_row(self, data):
        return next(t for t in data["tvs"] if t["id"] == self.office.id)

    def test_admin_only(self):
        self.assertEqual(self.c.get(reverse("frame_tvs")).status_code, 403)
        self.assertEqual(self.c.get(reverse("frame_tvs_state")).status_code, 403)
        self.assertEqual(self.c.post(reverse("frame_tv_pair", args=[self.office.id])).status_code, 403)
        self.assertEqual(self.c.post(reverse("frame_tvs_scan")).status_code, 403)
        self.hub_stay = cur()  # a guest is no admin either
        service.evaluate()
        self.assertEqual(self.c.get(reverse("frame_tvs")).status_code, 403)
        self.assertEqual(self.office.token, "")

    def test_page_lists_tvs_with_the_steps(self):
        self.c.force_login(self.admin)
        r = self.c.get(reverse("frame_tvs"))
        self.assertContains(r, "Access Notification")
        self.assertContains(r, "Office television")
        row = self.office_row(self.c.get(reverse("frame_tvs_state")).json())
        self.assertEqual((row["paired"], row["pair"]), (False, None))

    def test_pair_now_ignores_the_half_hour_wait(self):
        sync.maybe_pair(self.office)  # the worker asked a minute ago (nobody answered)
        TV.objects.filter(id=self.office.id).update(token="")
        sync._pair_status.clear()
        r = self.pair(lambda host: "tok-new")
        self.assertEqual(r.status_code, 200)
        self.office.refresh_from_db()
        self.assertEqual(self.office.token, "tok-new")
        self.assertEqual(self.office_row(r.json())["pair"]["state"], "paired")
        self.assertEqual(self.c.post(reverse("frame_tv_pair", args=[self.office.id])).status_code, 400)

    def test_each_failure_says_what_to_do(self):
        def raises(exc):
            def f(host):
                raise exc
            return f
        for exc, state in ((tvlib.PairDenied("no"), "denied"), (tvlib.PairTimeout("slow"), "timeout"),
                           (tvlib.Standby("off"), "standby"), (tvlib.Offline("gone"), "offline"),
                           (RuntimeError("weird"), "failed")):
            sync._pair_status.clear()
            r = self.pair(raises(exc))
            self.assertEqual(self.office_row(r.json())["pair"]["state"], state, exc)
            self.office.refresh_from_db()
            self.assertEqual(self.office.token, "")

    def test_pair_errors_from_the_tv_library(self):
        class UnauthorizedError(Exception):
            pass
        self.assertIsInstance(tvlib.pair_error(UnauthorizedError("x")), tvlib.PairDenied)
        self.assertIsInstance(tvlib.pair_error(TimeoutError("timed out")), tvlib.PairTimeout)
        self.assertIsInstance(tvlib.pair_error(ConnectionRefusedError("refused")), tvlib.Offline)

    def test_pairing_asks_only_a_tv_that_is_on(self):
        with patch("frame.tv.describe", return_value={"on": False}):
            with self.assertRaises(tvlib.Standby):
                tvlib.pair("192.168.10.124")

    def test_a_tv_asking_to_allow_is_left_alone_not_asked_every_pass(self):
        """Each connection puts the Allow prompt up again: one ask, then wait (or Ask again)."""
        TV.objects.filter(id=self.office.id).update(token="tok")
        self.office.refresh_from_db()
        fake = FakeTV.tvs["192.168.10.124"]
        fake["fail"] = tvlib.WaitingForAllow("Connection timed out")
        sync.sync_tv(self.office)
        for _ in range(3):
            sync.sync_tv(self.office)
        self.assertEqual(fake["log"].count("list"), 1)
        self.office.refresh_from_db()
        self.assertEqual((self.office.token, self.office.error), ("tok", sync.ALLOW_ERROR))
        self.c.force_login(self.admin)
        row = self.office_row(self.c.get(reverse("frame_tvs_state")).json())
        self.assertTrue(row["asking_allow"])
        self.assertTrue(self.c.get(reverse("frame_state")).json()["tvs"][0]["asking_allow"])
        # Ask again: a fresh pairing, whose token replaces the old one.
        r = self.pair(lambda host: "tok-2")
        self.assertEqual(r.status_code, 200)
        self.assertFalse(self.office_row(r.json())["asking_allow"])
        self.office.refresh_from_db()
        self.assertEqual(self.office.token, "tok-2")
        del fake["fail"]
        sync.sync_tv(self.office)
        self.assertEqual(fake["log"].count("list"), 2)

    def test_tries_again_after_the_wait(self):
        TV.objects.filter(id=self.office.id).update(token="tok")
        self.office.refresh_from_db()
        fake = FakeTV.tvs["192.168.10.124"]
        fake["fail"] = tvlib.WaitingForAllow("timed out")
        sync.sync_tv(self.office)
        del fake["fail"]  # someone pressed Allow
        sync._asking[self.office.id] -= sync.PAIR_RETRY
        sync.sync_tv(self.office)
        self.assertEqual(fake["log"].count("list"), 2)
        self.assertFalse(sync.asking_allow(self.office.id))
        self.office.refresh_from_db()
        self.assertEqual(self.office.error, "")

    def test_look_now(self):
        self.c.force_login(self.admin)
        with patch("frame.worker.poke") as poke:
            self.assertTrue(self.c.post(reverse("frame_tvs_scan")).json()["looking"])
        poke.assert_called_once()
        self.assertIsNone(worker._last_discover)
        with patch("frame.discovery.discover"):
            worker._discover_if_due()
        self.assertFalse(worker.discovering())


class DeadlineTests(SimpleTestCase):
    """A TV that never answers must not hang the worker (seen: stuck mid-upload for good)."""

    def test_call_past_its_deadline_fails(self):
        import threading
        import time as t

        gone = threading.Event()

        class Sock:
            def shutdown(self, how):
                gone.set()

        class Art:
            connection = type("C", (), {"sock": Sock()})()

            def close(self):
                pass

        def stuck(art):
            if not gone.wait(5):  # samsungtvws waits like this, forever
                return "never"
            raise OSError("socket shut")

        c = tvlib.FrameClient("10.0.0.1", "tok")
        c._art = Art()
        start = t.monotonic()
        with self.assertRaisesRegex(tvlib.TVError, "stopped answering"):
            c._call(stuck, deadline=0.2)
        self.assertLess(t.monotonic() - start, 2)
        # A quick call is unaffected and the next call starts a fresh timer.
        c._art = Art()
        gone.clear()
        self.assertEqual(c._call(lambda art: "ok", deadline=0.2), "ok")
        t.sleep(0.4)
        self.assertFalse(gone.is_set())
        self.assertNotIsInstance(self._stall(c, lambda: c.my_photos()), tvlib.ReplyLost)

    def _stall(self, c, call):
        """What ``call`` raises when the TV goes quiet on it."""
        import threading

        gone = threading.Event()

        class Art:
            connection = type("C", (), {"sock": type("S", (), {"shutdown": lambda s, how: gone.set()})()})()

            def close(self):
                pass

            def stuck(self, *a, **kw):
                gone.wait(5)
                raise OSError("socket shut")

            upload = available = stuck

        c._art = Art()
        with patch.object(tvlib, "UPLOAD_DEADLINE", 0.2), patch.object(tvlib, "CALL_DEADLINE", 0.2):
            with self.assertRaises(tvlib.TVError) as cm:
                call()
        return cm.exception

    def test_upload_the_tv_goes_quiet_on_is_a_lost_reply(self):
        # Sync then looks for the photo on the TV instead of failing the pass.
        c = tvlib.FrameClient("10.0.0.1", "tok")
        self.assertIsInstance(self._stall(c, lambda: c.upload(b"jpeg")), tvlib.ReplyLost)

    def test_lost_reply_logs_what_the_tv_sent(self):
        # The evidence for why the TV sometimes never sends image_added.
        import json
        import threading

        gone = threading.Event()

        def d2d(**data):
            return json.dumps({"event": "d2d_service_message", "data": json.dumps(data)})

        class Conn:
            sock = type("S", (), {"shutdown": lambda s, how: gone.set()})()
            msgs = [json.dumps({"event": "ms.channel.connect", "data": {"token": "secret-token"}}),
                    d2d(event="ready_to_use", request_id="r1"),
                    d2d(event="go_to_standby"), b"\x00binary"]

            def recv(self):
                if self.msgs:
                    return self.msgs.pop(0)
                gone.wait(5)
                raise OSError("socket shut")

        c = tvlib.FrameClient("10.0.0.1", "tok")
        c._heard.append((0, "before the upload"))

        class Art:
            connection = tvlib._Recorder(Conn(), c._heard)

            def close(self):
                pass

            def upload(self, *a, **kw):
                while True:
                    self.connection.recv()

        c._art = Art()
        with patch.object(tvlib, "UPLOAD_DEADLINE", 0.3), self.assertLogs("frame.tv", "WARNING") as logs:
            with self.assertRaises(tvlib.ReplyLost):
                c.upload(b"jpeg")
        text = "\n".join(logs.output)
        self.assertIn("4 byte upload; it sent 4 messages", text)
        for what in ("ms.channel.connect", "ready_to_use request_id=r1", "go_to_standby", "<bytes 7>"):
            self.assertIn(what, text)
        self.assertNotIn("secret-token", text)
        self.assertNotIn("before the upload", text)


class TileTests(Base):
    def test_tile_never_talks_about_tv_setup(self):
        from frame.homepage import status
        self.assertEqual(status().text, "0 photos")  # no TVs yet
        TV.objects.create(name="Office television", host="192.168.10.124", uid="uuid-o")  # unpaired
        self.assertNotIn("pair", status().text.lower())
        self.assertEqual(status().text, "0 photos")


class TokenTests(SimpleTestCase):
    class Conn:
        """A TV's websocket that sends ``events`` (``None`` = no answer: timeout)."""

        def __init__(self, events):
            self.events = list(events)
            self.timeout = None
            self.closed = False

        def recv(self):
            import json
            ev = self.events.pop(0) if self.events else None
            if ev is None:
                raise TimeoutError("timed out")
            return json.dumps(ev if isinstance(ev, dict) else {"event": ev})

        def settimeout(self, t):
            self.timeout = t

        def close(self):
            self.closed = True

    def tv(self, *scripts):
        """Patch the connector: the n-th open gets ``scripts[n]``. Returns the opens made."""
        opens = []

        def connect(url, timeout):
            conn = self.Conn(scripts[len(opens)])
            opens.append({"token": "token=" in url, "timeout": timeout, "conn": conn})
            return conn

        p = patch.object(tvlib, "_connect", connect)
        p.start()
        self.addCleanup(p.stop)
        return opens

    OK = ["ms.channel.connect", "ms.channel.ready"]

    def test_open_waits_long_enough_to_press_allow(self):
        """Opening waits ALLOW_WAIT (someone may be walking to the remote); after that each
        call uses the normal timeout."""
        opens = self.tv(self.OK)
        art = tvlib.FrameClient("10.0.0.1", "tok")._conn()
        self.assertEqual(tvlib.ALLOW_WAIT, 60)
        self.assertEqual(opens[0]["timeout"], tvlib.ALLOW_WAIT)
        self.assertEqual((opens[0]["conn"].timeout, art.timeout), (tvlib.TIMEOUT, tvlib.TIMEOUT))
        self.assertIs(art.connection._conn, opens[0]["conn"])

    def test_connects_without_the_token_first(self):
        """The Living Room TV refuses Frame's token after every wake (and puts the Allow
        prompt up) but always lets a token-less Frame in, as do TVs on Frame's subnet."""
        opens = self.tv(self.OK)
        tvlib.FrameClient("10.0.0.1", "tok")._conn()
        self.assertEqual([o["token"] for o in opens], [False])

    def test_falls_back_to_the_token_if_the_tv_refuses(self):
        opens = self.tv(["ms.channel.unauthorized"], self.OK)
        tvlib.FrameClient("10.0.0.1", "tok")._conn()
        self.assertEqual([o["token"] for o in opens], [False, True])
        self.assertTrue(opens[0]["conn"].closed)

    def test_refused_both_ways_is_not_paired(self):
        self.tv(["ms.channel.unauthorized"], ["ms.channel.unauthorized"])
        self.assertRaises(tvlib.NotPaired, tvlib.FrameClient("10.0.0.1", "tok").art_mode)
        self.tv(["ms.channel.unauthorized"])
        self.assertRaises(tvlib.NotPaired, tvlib.FrameClient("10.0.0.1", "")._conn)

    def test_chatter_before_connect_is_skipped(self):
        """Right after a wake the TV sends d2d_service_message before ms.channel.connect;
        after the last connection closed it sends ms.channel.clientDisconnect first.
        samsungtvws failed on these and Frame took them for the Allow prompt (30 min back-off)."""
        d2d = {"event": "d2d_service_message", "data": '{"event": "slideshow_image_changed"}'}
        for script in ([d2d, d2d] + self.OK,
                       [{"event": "ms.channel.clientDisconnect", "data": {}}] + self.OK,
                       ["ms.channel.connect", "ms.channel.clientConnect", d2d, "ms.channel.ready"]):
            opens = self.tv(script)
            art = tvlib.FrameClient("10.0.0.1", "tok")._conn()
            self.assertIs(art.connection._conn, opens[0]["conn"])

    def test_prompt_timing_out_is_waiting_for_allow(self):
        """While the TV shows its Allow prompt it sends d2d events, then ms.channel.timeOut
        after 30 s; or Frame's own wait runs out first."""
        d2d = {"event": "d2d_service_message", "data": "{}"}
        for script in ([d2d, d2d, "ms.channel.timeOut"], [d2d, None]):
            opens = self.tv(script)
            self.assertRaises(tvlib.WaitingForAllow, tvlib.FrameClient("10.0.0.1", "tok").art_mode)
            self.assertEqual(len(opens), 1)  # never a second prompt on top
            self.assertTrue(opens[0]["conn"].closed)

    def test_client_notices_a_new_token(self):
        class Art:
            token = "tok"

            def get_artmode(self):
                self.token = "tok-new"  # what samsungtvws does on ms.channel.connect
                return "on"

        c = tvlib.FrameClient("10.0.0.1", "tok")
        c._art = Art()
        self.assertTrue(c.art_mode())
        self.assertEqual(c.new_token, "tok-new")
        c2 = tvlib.FrameClient("10.0.0.1", "tok")
        c2._art = type("Same", (), {"token": "tok", "get_artmode": lambda self: "on"})()
        c2.art_mode()
        self.assertIsNone(c2.new_token)

    def test_no_answer_while_opening_is_the_allow_prompt(self):
        """A TV showing its Allow prompt never sends ms.channel.connect, so the open times
        out. Once connected, a timeout is just a timeout."""
        class WebSocketTimeoutException(Exception):
            pass

        def art(exc, connection=None):
            def boom(self):
                raise exc
            return type("Art", (), {"token": "tok", "connection": connection, "get_artmode": boom,
                                    "close": lambda self: None})()

        for exc in (WebSocketTimeoutException("Connection timed out"), TimeoutError("timed out")):
            c = tvlib.FrameClient("10.0.0.1", "tok")
            c._art = art(exc)
            self.assertRaises(tvlib.WaitingForAllow, c.art_mode)
        c = tvlib.FrameClient("10.0.0.1", "tok")
        c._art = art(WebSocketTimeoutException("Connection timed out"), connection=object())
        with self.assertRaises(tvlib.TVError) as cm:
            c.art_mode()
        self.assertNotIsInstance(cm.exception, tvlib.WaitingForAllow)


class PluginTests(SimpleTestCase):
    def test_plugin_importable(self):
        assert_plugin_importable("frame.plugin")

    def test_manifest(self):
        from frame.plugin import spec
        self.assertEqual((spec.network, spec.lifecycle), ("lan", "always"))
        self.assertIn("stays.read", spec.permissions)
        self.assertTrue((ROOT / "static" / spec.tiles[0].icon).exists())
        self.assertEqual(reverse("frame_state"), "/frame/api/state/")

    def test_settings_manage_tvs(self):
        from frame.plugin import spec
        by_key = {x.key: x for x in spec.settings}
        self.assertEqual(by_key["skip_tvs"].choices_from, "frame.discovery.tv_choices")
        self.assertIn("scan_subnets", by_key)
        self.assertNotIn("interval", by_key)  # set in the app, by anyone using it
        self.assertEqual([(pg.title, pg.url_name) for pg in spec.settings_pages], [("TVs", "frame_tvs")])
        js = (ROOT / "static" / "frame" / "frame.js").read_text()
        self.assertNotIn("add-tv", js)  # TVs are managed in Settings, not in the app

    def test_hub_page_is_dark_like_the_other_apps(self):
        # Bootstrap's body is white; the page must set the shared dark backdrop itself.
        self.assertIn("{% block body_class %}fr-page{% endblock %}",
                      (ROOT / "templates" / "frame" / "index.html").read_text())
        css = (ROOT / "static" / "frame" / "frame.css").read_text()
        self.assertRegex(css, r"body\.fr-page\s*\{\s*background: radial-gradient\([^)]*#1d3350")

    def test_templates_escape_and_never_inline_family_photos(self):
        js = (ROOT / "static" / "frame" / "guest.js").read_text()
        self.assertNotIn("family\"", js.replace("family ", ""))  # phone page gets photos only from the API

class NoNativeDialogTests(SimpleTestCase):
    # The hub shows the app in a sandboxed iframe without allow-modals, so
    # confirm()/alert()/prompt() are silently ignored there (bulk delete did nothing).
    def test_static_js_has_no_native_dialogs(self):
        import re
        pattern = re.compile(r"(?<![\w.$])(?:(?:window|self|top|parent)\.)?(confirm|alert|prompt)\s*\(")
        static = pathlib.Path(__file__).resolve().parents[1] / "static" / "frame"
        found = []
        for path in static.glob("*.js"):
            text = re.sub(r"/\*.*?\*/|//[^\n]*", "", path.read_text(encoding="utf-8"), flags=re.S)
            found += ["%s: %s()" % (path.name, m.group(1)) for m in pattern.finditer(text)]
        self.assertEqual(found, [])

    def test_every_button_action_is_handled(self):
        """A button whose data-act/data-* nothing reads does nothing when tapped."""
        import re
        static = pathlib.Path(__file__).resolve().parents[1] / "static" / "frame"
        texts = {p.name: p.read_text(encoding="utf-8") for p in static.glob("*.js")}
        alljs = "\n".join(texts.values())
        missing = []
        for name, text in texts.items():
            for v in set(re.findall(r'data-act="([\w-]+)"', text)):
                if not re.search(r'case "%s"|act === "%s"' % (v, v), text):
                    missing.append("%s: data-act=%s" % (name, v))
            for a in set(re.findall(r"data-([a-z][a-z-]*)[=\s>\"']", text)) - {"act"}:
                camel = re.sub(r"-(\w)", lambda m: m.group(1).upper(), a)
                if not re.search(r"\.%s\b|\[data-%s[\]=]|dataset\.%s\b" % (camel, a, camel), alljs):
                    missing.append("%s: data-%s" % (name, a))
        self.assertEqual(missing, [])


class FakeHA:
    """Home Assistant as the broker shows it to Frame: switches the TVs are plugged into."""

    def __init__(self, test):
        self.test = test
        self.states = {}
        self.calls = []

    def get_entity_state(self, entity_id, **kw):
        s = self.states.get(entity_id)
        return {"entity_id": entity_id, "state": s} if s else None

    def call_service(self, domain, service_name, entity_id, extra=None, **kw):
        self.calls.append((domain, service_name, entity_id))
        on = service_name == "turn_on"
        self.states[entity_id] = "on" if on else "off"
        host = self.test.plugged.get(entity_id)
        if host:
            if on:
                self.test.offline.discard(host)
                FakeTV.tvs[host]["standby"] = True  # a TV comes back from a power cut in standby
            else:
                self.test.offline.add(host)
        return True, None

    def get_all_states(self, **kw):
        return [{"entity_id": e, "state": s, "attributes": {"friendly_name": e.split(".")[1].replace("_", " ")}}
                for e, s in self.states.items()]


class OccupancyTests(Base):
    """Away: Frame's photos off every TV, TVs and their outlets off. Home: all back as it was."""

    def setUp(self):
        super().setUp()
        from bdh_sdk import ha

        self.admin = get_user_model().objects.create_user("stefan", password="x", is_staff=True)
        self.c = Client()
        self.offline, self.plugged, self.n = set(), {}, 0
        self.ha = FakeHA(self)
        ha.set_backend(self.ha)
        self.addCleanup(ha.set_backend, None)

        def describe(host):
            if host in self.offline:
                raise tvlib.Offline("gone")
            fake = FakeTV.tvs.get(host)
            return {"uid": "", "name": "Living Room", "model": "QN55LS03", "frame": True,
                    "on": bool(fake) and not fake.get("standby")}

        def power_on(host, token="", ip_token="", mac=""):
            FakeTV.tvs[host]["standby"] = False

        def power_off(host, token="", ip_token=""):
            FakeTV.tvs[host]["standby"] = True

        for name, fn in (("frame.tv.describe", describe), ("frame.tv.power_on", power_on),
                         ("frame.tv.power_off", power_off), ("frame.tv.wake_on_lan", None)):
            p = patch(name, side_effect=fn)
            setattr(self, name.rsplit(".", 1)[1], p.start())
            self.addCleanup(p.stop)
        p = patch("frame.service.wake_worker")
        self.wake = p.start()
        self.addCleanup(p.stop)

    def plug(self, t, entity, state="on"):
        TV.objects.filter(id=t.id).update(socket=entity)
        self.ha.states[entity] = state
        self.plugged[entity] = t.host
        if state == "off":
            self.offline.add(t.host)

    def ask(self, state):
        self.n += 1
        occupancy.request(state, f"r{self.n}")

    def work(self, times=1):
        for _ in range(times):
            occupancy.work(service.evaluate())

    def status(self):
        s = occupancy.status()
        return (s.state, s.phase, s.detail)

    def photos(self, t):
        return FakeTV.tvs[t.host]["photos"]

    def two_tvs_with_photos(self):
        a, b = self.tv("10.0.0.1"), self.tv("10.0.0.2")
        TV.objects.filter(id=b.id).update(name="Office")
        self.plug(a, "switch.a")
        self.plug(b, "switch.b")
        self.family(2)
        sync.sync_all()
        self.assertEqual(Placement.objects.count(), 4)
        FakeTV.tvs[b.host]["standby"] = True  # the office TV was off
        return a, b

    def test_away_clears_photos_and_turns_tvs_and_outlets_off(self):
        a, b = self.two_tvs_with_photos()
        self.wake.reset_mock()
        self.ask("away")
        self.assertEqual(self.status(), ("away", "working", "0 of 2 TVs cleared"))
        self.wake.assert_called_once()
        self.assertEqual(occupancy.interval(), occupancy.WORK_INTERVAL)
        self.work()
        self.assertEqual(self.status(), ("away", "done", "All 2 TVs cleared"))
        self.assertIsNone(occupancy.interval())
        for t in (a, b):
            self.assertEqual(self.photos(t), ["MY_F0001"])  # the TV's own photo stays
            self.assertEqual(FakeTV.tvs[t.host]["slideshow"], (0, False))
        self.assertFalse(Placement.objects.exists())
        self.assertEqual(self.ha.states, {"switch.a": "off", "switch.b": "off"})
        # Nothing goes back up while away, even if a TV is turned back on.
        self.offline.clear()
        FakeTV.tvs[a.host]["standby"] = False
        with patch("frame.worker._discover_if_due"):
            worker.tick()
        sync.sync_all()
        self.assertFalse(Placement.objects.exists())
        self.assertEqual(self.photos(a), ["MY_F0001"])

    def test_home_turns_outlets_on_puts_photos_back_and_leaves_tvs_in_standby(self):
        a, b = self.two_tvs_with_photos()
        self.ask("away")
        self.work()
        self.ask("home")
        self.assertEqual(self.status(), ("home", "working", "0 of 2 TVs ready"))
        self.work()  # outlets on; the TVs start up
        self.assertEqual(self.ha.states, {"switch.a": "on", "switch.b": "on"})
        self.assertEqual(self.status(), ("home", "working",
                                         "0 of 2 TVs ready; Living Room: starting up; Office: starting up"))
        self.work()
        self.assertEqual(self.status(), ("home", "done", "All 2 TVs ready"))
        for t in (a, b):
            self.assertEqual(len(self.photos(t)), 3)
        self.assertEqual(Placement.objects.count(), 4)
        # Every TV ends in standby, whatever it was before away (a was on, b was off).
        self.assertTrue(FakeTV.tvs[a.host]["standby"])
        self.assertTrue(FakeTV.tvs[b.host]["standby"])

    def test_home_for_a_guest_stay_puts_no_family_photos_up(self):
        t = self.tv()
        self.plug(t, "switch.t")
        self.family(2)
        sync.sync_all()
        self.ask("away")
        self.work()
        self.assertFalse(Placement.objects.exists())
        self.hub_stay = cur(arrival=timezone.now() + timedelta(minutes=1))
        self.work(3)  # the guests' stay brings Frame home by itself
        self.assertEqual(self.status(), ("home", "done", "The TV is ready"))
        self.assertEqual(self.ha.states["switch.t"], "on")
        self.assertEqual(self.photos(t), ["MY_F0001"])  # the TV's own photo, no family ones
        self.assertTrue(FakeTV.tvs[t.host]["standby"])

    def test_a_left_alone_tv_gets_its_outlet_back_on_but_is_not_touched(self):
        t = self.tv()
        self.plug(t, "switch.t")
        self.ask("away")
        self.work()
        self.assertEqual(self.ha.states["switch.t"], "off")
        self.settings["skip_tvs"] = f'["host:{t.host}"]'
        self.ask("home")
        offs, ons = self.power_off.call_count, self.power_on.call_count
        self.work(2)
        self.assertEqual(self.ha.states["switch.t"], "on")
        self.assertEqual((self.power_off.call_count, self.power_on.call_count), (offs, ons))
        self.assertEqual(self.status(), ("home", "done", "The TV is ready"))

    def test_a_tv_frame_cant_reach_still_gets_cleared(self):
        a, b = self.tv("10.0.0.1"), self.tv("10.0.0.2")
        TV.objects.filter(id=b.id).update(name="Office")
        self.family(1)
        sync.sync_all()
        self.plug(a, "switch.a", "off")  # someone switched it off with Frame's photos on it
        self.offline.add(b.host)  # no outlet and not answering
        self.ask("away")
        self.work()
        self.assertEqual(self.ha.states["switch.a"], "on")
        self.assertEqual(self.status(), ("away", "working",
                                         "0 of 2 TVs cleared; Living Room: turned its outlet on to clear it; "
                                         "Office: can't be reached; its photos are still on it"))
        self.work()
        self.assertEqual(self.photos(a), ["MY_F0001"])
        self.assertEqual(self.ha.states["switch.a"], "off")
        # Only a TV Frame can do nothing about is left: say so now, keep trying.
        self.assertEqual(self.status(), ("away", "partial",
                                         "1 of 2 TVs cleared; Office: can't be reached; its photos are still on it"))
        self.offline.discard(b.host)
        self.work()
        self.assertEqual(self.photos(b), ["MY_F0001"])
        self.assertEqual(self.status(), ("away", "done", "All 2 TVs cleared"))

    def test_slow_work_is_partial_after_the_deadline(self):
        from datetime import timedelta

        t = self.tv()
        self.family(1)
        sync.sync_all()
        sync.note_offline(t.id)  # just came back: it gets time to start up
        with patch("frame.sync.SETTLE", 600):
            self.ask("away")
            self.work()
            self.assertEqual(self.status(), ("away", "working", "0 of 1 TVs cleared; Living Room: starting up"))
            Occupancy.objects.update(since=timezone.now() - timedelta(seconds=occupancy.AWAY_PARTIAL))
            occupancy.refresh()
            self.assertEqual(self.status()[1], "partial")
        self.work()
        self.assertEqual(self.status(), ("away", "done", "The TV is cleared"))

    def test_going_away_stops_photos_mid_upload(self):
        t = self.tv()
        self.family(3)
        fake = FakeTV.tvs[t.host]
        fake["on_upload"] = lambda: (fake.pop("on_upload"), occupancy.request("away", "r-away"))
        self.assertFalse(sync.sync_tv(t))
        self.assertEqual(len([e for e in fake["log"] if e[0] == "upload"]), 1)
        t.refresh_from_db()
        self.assertEqual(t.error, "")  # stopping isn't a fault
        sync.sync_all()
        self.assertEqual(len([e for e in fake["log"] if e[0] == "upload"]), 1)
        self.work()
        self.assertEqual(self.photos(t), ["MY_F0001"])

    def test_preparing_then_home_is_one_trip(self):
        from bdh_sdk import occupancy as occ

        t = self.tv()
        self.plug(t, "switch.t")
        self.family(1)
        sync.sync_all()
        self.ask("away")
        self.work()
        self.ask("preparing")
        self.work(2)
        self.assertEqual(self.status(), ("preparing", "done", "The TV is ready"))
        calls, offs = len(self.ha.calls), self.power_off.call_count
        self.ask("home")
        self.assertEqual(self.status(), ("home", "done", "The TV is ready"))
        self.work()
        self.assertEqual((len(self.ha.calls), self.power_off.call_count), (calls, offs))
        self.wake.reset_mock()
        occupancy.request("home", f"r{self.n}")  # the same request again
        self.wake.assert_not_called()
        for bad in (("gone", "x"), ("away", ""), ("away", None)):
            with self.assertRaises(occ.BadRequest):
                occupancy.request(*bad)
        with self.assertRaises(occ.BadRequest):
            occupancy.request("away", "x", arrival="soon")
        self.assertEqual(occupancy.status().state, "home")

    def test_a_new_stay_while_away_brings_frame_home(self):
        self.tv()
        self.hub_stay = cur("k1")
        service.evaluate()
        self.ask("away")
        self.assertEqual(Occupancy.objects.get().away_stay_key, "k1")
        self.work()  # checkout day: the stay that was on is still on
        self.hub_stay = None
        self.work()
        self.assertEqual(occupancy.status().state, "away")
        self.hub_stay = cur("k2", guest="Smiths")
        self.work()
        s = occupancy.status()
        self.assertEqual((s.state, s.request_id), ("home", "auto:k2"))

    def test_before_frame_hears_of_a_stay_only_a_later_arrival_counts(self):
        from datetime import timedelta

        self.tv()
        self.ask("away")
        o = Occupancy.objects.get()
        self.assertEqual(o.away_stay_key, "?")
        self.hub_stay = cur("k1", arrival=o.away_at - timedelta(days=1))
        self.work()
        self.assertEqual(occupancy.status().state, "away")
        self.hub_stay = cur("k2", arrival=o.away_at + timedelta(hours=1))
        self.work()
        self.assertEqual(occupancy.status().state, "home")

    def test_carries_on_after_a_restart(self):
        a, b = self.tv("10.0.0.1"), self.tv("10.0.0.2")
        self.family(1)
        sync.sync_all()
        self.offline.add(b.host)
        self.ask("away")
        self.work()
        self.assertEqual(self.power_off.call_count, 1)
        occupancy.reset()  # Frame restarted
        sync._down.clear()
        self.offline.discard(b.host)
        self.work()
        self.assertEqual(self.power_off.call_count, 2)  # only the TV that wasn't done
        self.assertEqual(self.status(), ("away", "done", "All 2 TVs cleared"))

    def test_no_tvs(self):
        self.ask("away")
        self.assertEqual(self.status(), ("away", "done", "No TVs"))

    def test_a_tv_left_alone_only_loses_frames_photos(self):
        t = self.tv()
        self.plug(t, "switch.t")
        self.family(1)
        sync.sync_all()
        self.settings["skip_tvs"] = f'["host:{t.host}"]'
        self.ask("away")
        self.work()
        self.assertEqual(self.photos(t), ["MY_F0001"])
        self.assertEqual((self.ha.calls, self.power_off.call_count), ([], 0))
        self.assertEqual(self.status(), ("away", "done", "The TV is cleared"))
        self.ask("home")
        self.work()
        self.assertEqual((self.ha.calls, self.power_off.call_count, self.power_on.call_count), ([], 0, 0))

    def test_an_unavailable_switch_doesnt_hold_a_tv_up(self):
        t = self.tv()
        self.family(1)
        sync.sync_all()
        self.ask("away")
        self.work()
        self.plug(t, "switch.t", "unavailable")  # e.g. a Zigbee plug dropped off, still powering the TV
        FakeTV.tvs[t.host]["standby"] = False
        self.ask("home")
        self.work()
        self.assertEqual(self.ha.calls, [])
        self.assertEqual(self.status(), ("home", "done", "The TV is ready"))
        self.assertEqual(len(self.photos(t)), 2)

    def test_a_tv_woken_for_home_ends_in_standby(self):
        t = self.tv()
        TV.objects.filter(id=t.id).update(mac="00:11:22:33:44:55")
        self.offline.add(t.host)  # asleep long enough to drop off the network
        self.ask("away")
        self.work()
        self.ask("home")
        self.work()
        self.wake_on_lan.assert_called_once_with(t.host, "00:11:22:33:44:55")
        self.assertEqual(self.status()[1], "working")  # just woken: not stuck yet
        self.offline.discard(t.host)
        FakeTV.tvs[t.host]["standby"] = True
        self.family(1)
        self.work()
        self.assertEqual(self.status(), ("home", "done", "The TV is ready"))
        self.assertEqual(len(self.photos(t)), 2)
        self.assertTrue(FakeTV.tvs[t.host]["standby"])

    def test_a_tv_on_when_home_arrives_still_goes_to_standby(self):
        t = self.tv()
        FakeTV.tvs[t.host]["standby"] = True
        self.ask("away")
        self.work()
        FakeTV.tvs[t.host]["standby"] = False  # turned on while away
        self.ask("home")
        self.work()
        self.assertEqual(self.status()[1], "done")
        self.assertTrue(FakeTV.tvs[t.host]["standby"])

    def test_a_tv_left_alone_goes_back_to_standby_after_clearing(self):
        t = self.tv()
        self.family(1)
        sync.sync_all()
        self.settings["skip_tvs"] = f'["host:{t.host}"]'
        FakeTV.tvs[t.host]["standby"] = True
        self.ask("away")
        self.work()
        self.assertEqual(self.photos(t), ["MY_F0001"])
        self.assertTrue(FakeTV.tvs[t.host]["standby"])
        self.assertEqual(self.power_on.call_count, 1)

    def test_a_tv_found_while_home_has_nothing_to_do(self):
        self.tv()
        self.ask("away")
        self.ask("home")
        self.work()
        self.assertEqual(self.status(), ("home", "done", "The TV is ready"))
        discovery.remember([{"uid": "uuid-den", "host": "10.0.0.9", "name": "Den", "model": "QN55"}])
        self.assertEqual(TV.objects.get(uid="uuid-den").occ_gen, Occupancy.objects.get().gen)
        occupancy.refresh()
        self.assertEqual(self.status(), ("home", "done", "All 2 TVs ready"))
        self.ask("away")
        discovery.remember([{"uid": "uuid-den2", "host": "10.0.0.10", "name": "Den 2", "model": "QN55"}])
        self.assertEqual(TV.objects.get(uid="uuid-den2").occ_gen, 0)  # away: it gets cleared too

    def test_an_edited_booking_isnt_an_arrival(self):
        from datetime import timedelta

        self.tv()
        self.hub_stay = cur("k1", arrival=timezone.now() - timedelta(days=2))
        service.evaluate()
        self.ask("away")
        self.hub_stay = cur("k1-renamed", guest="Henderson-Smith family", arrival=self.hub_stay.arrival)
        self.work()
        self.assertEqual(occupancy.status().state, "away")

    def test_hooks(self):
        from frame.plugin import spec

        self.assertEqual((spec.occupancy, spec.occupancy_status, spec.occupancy_label),
                         ("frame.occupancy.request", "frame.occupancy.status", occupancy.LABEL))
        self.assertIn("ha.call:switch.turn_off", spec.permissions)
        self.assertEqual(self.status(), ("home", "done", ""))

    def test_admin_picks_a_tvs_outlet(self):
        t = self.tv()
        self.ha.states = {"switch.lr_tv_socket": "on", "light.kitchen": "on"}
        url = reverse("frame_tv_socket", args=[t.id])
        self.assertEqual(self.c.post(url, {"socket": "switch.lr_tv_socket"}).status_code, 403)
        self.c.force_login(self.admin)
        r = self.c.get(reverse("frame_tvs"))
        self.assertContains(r, "switch.lr_tv_socket")
        self.assertNotContains(r, "light.kitchen")
        r = self.c.post(url, {"socket": "switch.lr_tv_socket"})
        self.assertEqual(r.json()["tvs"][0]["socket"], "switch.lr_tv_socket")
        for bad in ("light.kitchen", "switch.a;b", "switch.LR", "switch."):
            self.assertEqual(self.c.post(url, {"socket": bad}).status_code, 400, bad)
        t.refresh_from_db()
        self.assertEqual(t.socket, "switch.lr_tv_socket")
        self.assertEqual(self.c.post(url, {"socket": ""}).json()["tvs"][0]["socket"], "")
        self.assertEqual(self.c.post(reverse("frame_tv_socket", args=[999]), {"socket": ""}).status_code, 404)
