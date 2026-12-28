import os
import tempfile
import unittest

from lrclean import store
from lrclean.rejects import (
    CatalogView,
    StaleFlags,
    base_index,
    check_fresh,
    is_kept,
    is_rejected,
    latest_views,
    partly_rejected,
    relative_only_flags,
    reject_set,
    sidecars_of,
    work_of,
)

P = "d:/lib/shoot-a/img_0001.arw"
SIDE = "d:/lib/shoot-a/img_0001.xmp"
OTHER = "d:/lib/shoot-a/img_0002.arw"
LIVE = "C:\\cats\\live.lrcat"


def view(source="C:/cats/a.lrcat", role="shoot", status="ok", excluded=False, picks=None,
         developed=None, photos=(), sidecars=(), orig=None, absolute=None):
    picks = picks or {}
    developed = developed if developed is not None else {k: [0] * len(v) for k, v in picks.items()}
    absolute = set(picks if absolute is None else absolute)
    return CatalogView(source, role, status, excluded, picks, developed,
                       set(photos) | set(picks), set(sidecars), orig or {},
                       frozenset(absolute), {k: len(v) for k, v in picks.items() if k in absolute})


class RejectedTest(unittest.TestCase):
    def test_every_pick_must_be_minus_one(self):
        """GIVEN image rows with various combinations of pick flags for a path
        WHEN is_rejected runs
        THEN it returns True only when at least one image exists and every pick is -1 (Rule 24)."""
        cases = {
            "master and copy": ([-1, -1], True),
            "only the master": ([-1, 0], False),
            "only a virtual copy": ([0, -1], False),
            "a None beside -1": ([-1, None], False),
            "a lone -1": ([-1], True),
            "a lone 1": ([1], False),
        }
        for name, (picks, want) in cases.items():
            with self.subTest(name):
                self.assertEqual(is_rejected(view(picks={P: picks}), P), want)

    def test_no_image_row_is_not_a_reject(self):
        """GIVEN a photo record with no image rows in the catalog view
        WHEN is_rejected runs
        THEN it returns False (Rule 24)."""
        self.assertFalse(is_rejected(view(photos=[P]), P))

    def test_only_a_readable_live_or_shoot_view_rejects(self):
        """GIVEN catalog views with partial, unreadable, excluded, old_state, or live status and role
        WHEN is_rejected runs
        THEN only non-excluded ok live or shoot views reject (Rule 24)."""
        cases = {"partial": {"status": "partial"}, "unreadable": {"status": "unreadable"},
                 "excluded": {"excluded": True}, "old_state": {"role": "old_state"}}
        for name, kw in cases.items():
            with self.subTest(name):
                self.assertFalse(is_rejected(view(picks={P: [-1]}, **kw), P))
        self.assertTrue(is_rejected(view(role="live", picks={P: [-1]}), P))

    def test_only_the_absolute_form_of_a_record_rejects(self):
        """GIVEN a rejected image whose path is absent, relative-only, or present in absolute form
        WHEN is_rejected runs
        THEN only the absolute form rejects (Rule 24)."""
        cases = {"no absolute row at all": (set(), False),
                 "relative form only, another path absolute": ({OTHER}, False),
                 "absolute form too": ({P, OTHER}, True)}
        for name, (absolute, want) in cases.items():
            with self.subTest(name):
                self.assertEqual(is_rejected(view(picks={P: [-1]}, absolute=absolute), P), want)

    def test_each_path_norm_is_judged_on_its_own_picks(self):
        """GIVEN two distinct normalised paths differing only by trailing space with different picks
        WHEN is_rejected runs
        THEN each path is judged strictly on its own picks (Rule 3, Rule 24)."""
        v = view(picks={P: [-1], "d:/lib/shoot-a/img_0001.arw ": [0]})
        self.assertTrue(is_rejected(v, P))
        self.assertFalse(is_rejected(v, "d:/lib/shoot-a/img_0001.arw "))


class KeptTest(unittest.TestCase):
    def test_recorded_photo_not_rejected_keeps(self):
        """GIVEN a catalog view recording a photo with a non-reject pick
        WHEN is_kept runs
        THEN it returns True (Rule 24, Rule 26)."""
        self.assertTrue(is_kept(view(picks={P: [0]}), P))

    def test_photo_record_without_image_row_keeps(self):
        """GIVEN a catalog view with a photo record and no image row
        WHEN is_kept runs
        THEN it returns True (Rule 24, Rule 26)."""
        self.assertTrue(is_kept(view(photos=[P]), P))

    def test_rejected_photo_does_not_keep_itself(self):
        """GIVEN a catalog view that rejects a photo
        WHEN is_kept runs for that photo
        THEN it returns False (Rule 24, Rule 26)."""
        self.assertFalse(is_kept(view(picks={P: [-1]}), P))

    def test_relative_form_only_photo_keeps_itself_and_its_sidecar(self):
        """GIVEN a photo flagged -1 only through the catalog-relative form and its sidecar
        WHEN is_kept runs
        THEN both the photo and its sidecar are kept (Rule 24)."""
        v = view(picks={P: [-1]}, sidecars=[SIDE], absolute={OTHER})
        self.assertTrue(is_kept(v, P))
        self.assertTrue(is_kept(v, SIDE))

    def test_sidecar_keeps_only_for_a_photo_not_rejected(self):
        """GIVEN a sidecar record sharing folder and base name with a rejected or kept photo
        WHEN is_kept runs
        THEN the sidecar is kept only when the photo is not rejected (Rule 24, Rule 26)."""
        self.assertFalse(is_kept(view(picks={P: [-1]}, sidecars=[SIDE]), SIDE))
        self.assertTrue(is_kept(view(picks={P: [0]}, sidecars=[SIDE]), SIDE))

    def test_sidecar_named_after_the_whole_photo_name_keeps_only_for_a_photo_not_rejected(self):
        """GIVEN a whole-name sidecar, which may end in a space or a dot, beside a rejected raw and a kept JPEG
        sharing its base name
        WHEN is_kept runs
        THEN the sidecar is kept only when at least one matching photo is not rejected (Rule 29)."""
        for end in ("", " ", "."):
            with self.subTest(end=end):
                double = P + ".xmp" + end
                self.assertNotEqual(double, SIDE)
                self.assertFalse(is_kept(view(picks={P: [-1]}, sidecars=[double]), double))
                self.assertTrue(is_kept(view(picks={P: [-1], "d:/lib/shoot-a/img_0001.jpg": [0]}, sidecars=[double]), double))

    def test_sidecar_named_after_the_whole_photo_name_is_kept_by_either_photo_it_names(self):
        """GIVEN a whole-name sidecar matching both a shorter and a longer photo name where one is kept and one is rejected
        WHEN is_kept runs
        THEN the sidecar is kept regardless of which photo is kept (Rule 29)."""
        double, longer = P + ".xmp", P + ".arw"
        self.assertNotEqual(longer, P)
        for kept, rejected in ((longer, P), (P, longer)):
            with self.subTest(kept=kept):
                self.assertTrue(is_kept(view(picks={kept: [0], rejected: [-1]}, sidecars=[double]), double))

    def test_sidecar_of_another_base_or_folder_does_not_keep(self):
        """GIVEN a kept photo in another folder or with another base name than the sidecar
        WHEN is_kept runs for the sidecar
        THEN it returns False (Rule 24)."""
        for name, photo in (("base", OTHER), ("folder", "d:/lib/shoot-b/img_0001.arw")):
            with self.subTest(name):
                self.assertFalse(is_kept(view(picks={photo: [0]}, sidecars=[SIDE]), SIDE))

    def test_sidecar_lookup_uses_the_index_given(self):
        """GIVEN a catalog view with a sidecar and an empty or populated prebuilt base_index
        WHEN is_kept runs
        THEN lookup uses the provided index (Rule 24)."""
        v = view(picks={P: [0]}, sidecars=[SIDE])
        self.assertFalse(is_kept(v, SIDE, base_index([])))
        self.assertTrue(is_kept(v, SIDE, base_index(v.photos)))

    def test_unrecorded_path_keeps_nothing(self):
        """GIVEN a catalog view recording a different file or same base with another extension
        WHEN is_kept runs for the unrecorded path
        THEN it returns False (Rule 3, Rule 24)."""
        for name, photo in (("another file", OTHER), ("same base, other extension", "d:/lib/shoot-a/img_0001.jpg")):
            with self.subTest(name):
                self.assertFalse(is_kept(view(picks={photo: [0]}), P))

    def test_only_readable_live_or_shoot_views_keep(self):
        """GIVEN catalog views across excluded, old_state, unreadable, partial, and live variants
        WHEN is_kept runs
        THEN only non-excluded ok or partial live and shoot views keep (Rule 26)."""
        cases = {"excluded": ({"excluded": True}, False), "old_state": ({"role": "old_state"}, False),
                 "unreadable": ({"status": "unreadable"}, False), "partial": ({"status": "partial"}, True),
                 "live": ({"role": "live"}, True)}
        for name, (kw, want) in cases.items():
            with self.subTest(name):
                self.assertEqual(is_kept(view(picks={P: [0]}, **kw), P), want)

    def test_keeper_position_does_not_matter(self):
        """GIVEN a keeping view ordered first, middle, or last among rejecting views
        WHEN is_kept and reject_set run
        THEN the keeper always keeps and reject_set counts both rejecting views (Rule 24, Rule 26)."""
        rejecting = lambda n: view(source=f"C:/cats/{n}.lrcat", picks={P: [-1]})
        keeping = view(source="C:/cats/keep.lrcat", picks={P: [0]})
        for name, views in {"first": [keeping, rejecting("x"), rejecting("y")],
                            "middle": [rejecting("x"), keeping, rejecting("y")],
                            "last": [rejecting("x"), rejecting("y"), keeping]}.items():
            with self.subTest(name):
                self.assertEqual([v.source for v in views if is_kept(v, P)], [keeping.source])
                self.assertEqual(len(reject_set(views)[P]), 2)

    def test_reject_set_lists_rejecting_views_in_view_order(self):
        """GIVEN rejecting and keeping views in a list
        WHEN reject_set runs
        THEN it preserves view order for rejecting views and omits unrejected paths (Rule 24)."""
        a, b = view(source="C:/cats/a.lrcat", picks={P: [-1]}), view(source="C:/cats/b.lrcat", picks={P: [-1]})
        self.assertEqual(reject_set([a, view(picks={P: [0]}), b])[P], [a, b])
        self.assertNotIn(OTHER, reject_set([a]))


class WorkTest(unittest.TestCase):
    def test_label_by_develop_state_and_pick(self):
        """GIVEN combinations of developed and pick values across images of a path
        WHEN work_of runs
        THEN it returns develop, pick, develop+pick, or empty per develop/pick state (Rule 26, Rule 28)."""
        cases = [("developed 1", [1], [0], "develop"), ("developed None keeps", [None], [0], "develop"),
                 ("developed 0 alone", [0], [0], ""), ("pick 1", [0], [1], "pick"),
                 ("pick 0", [0], [0], ""), ("pick -1", [0], [-1], ""), ("pick None", [0], [None], ""),
                 ("both", [1], [1], "develop+pick"), ("one of two images", [0, 1], [0, 0], "develop")]
        for name, dev, picks, want in cases:
            with self.subTest(name):
                v = view(picks={P: picks if len(picks) == len(dev) else picks * len(dev)},
                         developed={P: dev})
                self.assertEqual(work_of(v, P), want)

    def test_work_counts_through_the_relative_form(self):
        """GIVEN a develop adjustment or pick 1 recorded only through the catalog-relative form
        WHEN work_of runs
        THEN it counts the work (Rule 24, Rule 26)."""
        for name, dev, picks, want in (("develop", [1], [0], "develop"), ("pick", [0], [1], "pick")):
            with self.subTest(name):
                self.assertEqual(work_of(view(picks={P: picks}, developed={P: dev}, absolute={OTHER}), P), want)

    def test_work_counts_in_every_readable_view(self):
        """GIVEN rejecting, old_state, and partial views holding a pick
        WHEN work_of runs
        THEN all readable views report the work regardless of role or partial status (Rule 26)."""
        cases = {"rejecting": {"picks": {P: [-1, 1]}}, "old_state": {"role": "old_state"},
                 "partial": {"status": "partial"}}
        for name, kw in cases.items():
            with self.subTest(name):
                kw.setdefault("picks", {P: [1]})
                self.assertEqual(work_of(view(**kw), P), "pick")

    def test_excluded_unreadable_and_no_image_row_hold_none(self):
        """GIVEN excluded, unreadable, or image-less catalog views
        WHEN work_of runs
        THEN it returns empty string (Rule 26)."""
        for name, v in {"excluded": view(picks={P: [1]}, excluded=True),
                        "unreadable": view(picks={P: [1]}, status="unreadable"),
                        "no image row": view(photos=[P])}.items():
            with self.subTest(name):
                self.assertEqual(work_of(v, P), "")

    def test_work_position_does_not_matter(self):
        """GIVEN a view with work placed first, middle, or last among views without work
        WHEN work_of runs across views
        THEN exactly one view reports the work regardless of order (Rule 26)."""
        work, none = view(picks={P: [1]}), view(picks={P: [0]})
        for name, views in {"first": [work, none, none], "middle": [none, work, none],
                            "last": [none, none, work]}.items():
            with self.subTest(name):
                self.assertEqual([work_of(v, P) for v in views].count("pick"), 1)

    def test_is_kept_ignores_work(self):
        """GIVEN a rejected photo with develop work
        WHEN is_kept runs
        THEN it returns False because work is guarded separately from record keeping (Rule 24, Rule 26)."""
        self.assertFalse(is_kept(view(picks={P: [-1]}, developed={P: [1]}), P))


class SidecarsTest(unittest.TestCase):
    def rejecting(self, n, sidecars, orig=None, picks=None):
        return view(source=f"C:/cats/{n}.lrcat", picks=picks or {P: [-1]}, sidecars=sidecars, orig=orig)

    def test_sidecar_recorded_by_which_rejecting_view(self):
        """GIVEN a sidecar recorded in any position among rejecting views
        WHEN sidecars_of runs
        THEN it returns the normalised-to-original sidecar mapping (Rule 29)."""
        a, b, c = (self.rejecting("a", []), self.rejecting("b", []), self.rejecting("c", []))
        withside = lambda v: v._replace(sidecars={SIDE}, orig={SIDE: "D:/Lib/shoot-a/IMG_0001.xmp"})
        cases = {"second of two": [a, withside(b)], "first of two": [withside(a), b],
                 "middle of three": [a, withside(b), c], "last of three": [a, b, withside(c)]}
        for name, views in cases.items():
            with self.subTest(name):
                self.assertEqual(sidecars_of(views, P), {SIDE: "D:/Lib/shoot-a/IMG_0001.xmp"})

    def test_first_view_spelling_wins(self):
        """GIVEN two rejecting views recording the same sidecar path with different original spellings
        WHEN sidecars_of runs
        THEN the first view's original spelling is returned (Rule 29)."""
        a = self.rejecting("a", [SIDE], {SIDE: "D:/one/IMG_0001.xmp"})
        b = self.rejecting("b", [SIDE], {SIDE: "D:/two/IMG_0001.xmp"})
        self.assertEqual(sidecars_of([a, b], P), {SIDE: "D:/one/IMG_0001.xmp"})

    def test_sidecar_of_a_view_that_does_not_reject_is_not_returned(self):
        """GIVEN a non-rejecting view recording a sidecar
        WHEN sidecars_of runs
        THEN no sidecars are returned (Rule 29)."""
        keeper = view(picks={P: [0]}, sidecars=[SIDE])
        self.assertEqual(sidecars_of([keeper], P), {})

    def test_other_base_other_folder_and_the_path_itself_are_not_returned(self):
        """GIVEN a rejecting view recording a different base sidecar, different folder sidecar, and the photo itself
        WHEN sidecars_of runs
        THEN none are returned as sidecars (Rule 29)."""
        v = self.rejecting("a", ["d:/lib/shoot-a/img_0002.xmp", "d:/lib/shoot-b/img_0001.xmp", P])
        self.assertEqual(sidecars_of([v], P), {})

    def test_sidecar_named_after_the_whole_photo_name_is_returned_beside_the_base_name_one(self):
        """GIVEN a rejecting view with whole-name .xmp/.acr sidecars alongside a base-name sidecar
        WHEN sidecars_of runs
        THEN all matching sidecars are returned (Rule 29)."""
        jpg = "d:/lib/shoot-a/img_0001.jpg"
        cases = {"raw .xmp only": (P, [P + ".xmp"]), "raw .xmp beside the base name one": (P, [P + ".xmp", SIDE]),
                 "raw .acr": (P, [P + ".acr"]), "jpeg .xmp": (jpg, [jpg + ".xmp"])}
        for name, (photo, sides) in cases.items():
            with self.subTest(name):
                self.assertNotIn(photo, sides)
                v = self.rejecting("a", sides, picks={photo: [-1]})
                self.assertEqual(sidecars_of([v], photo), {s: s for s in sides})

    def test_dotted_photo_name_is_not_the_sidecar_owner_of_its_first_part(self):
        """GIVEN dotted photo names, whole-name sidecars, and photo-named JPEGs
        WHEN sidecars_of runs
        THEN only valid base-name or whole-name sidecars match (Rule 29)."""
        dotted, short = "d:/lib/shoot-a/shoot.2019.arw", "d:/lib/shoot-a/shoot.arw"
        cases = {"dotted photo, first-part sidecar": (dotted, "d:/lib/shoot-a/shoot.xmp", {}),
                 "first-part photo, dotted sidecar": (short, "d:/lib/shoot-a/shoot.2019.xmp", {}),
                 "dotted photo, its own sidecar": (dotted, "d:/lib/shoot-a/shoot.2019.xmp",
                                                   {"d:/lib/shoot-a/shoot.2019.xmp": "d:/lib/shoot-a/shoot.2019.xmp"}),
                 "photo-named jpeg is no sidecar of the raw": (P, P + ".jpg", {}),
                 "photo named with a photo extension, its base-name sidecar": (P + ".arw", P + ".xmp", {P + ".xmp": P + ".xmp"}),
                 "photo, the sidecar named after its whole name": (P, P + ".xmp", {P + ".xmp": P + ".xmp"}),
                 # A whole-name sidecar carries two stems (img_0001.arw and img_0001); SIDE matches the second.
                 "reject that is a whole-name sidecar, its photo's base-name sidecar": (P + ".xmp", SIDE, {SIDE: SIDE})}
        for name, (photo, side, want) in cases.items():
            with self.subTest(name):
                self.assertNotEqual(photo, side)
                v = self.rejecting("a", [side], picks={photo: [-1]})
                self.assertEqual(sidecars_of([v], photo), want)

    def test_files_scan_adds_only_the_whole_name_sidecars_with_their_spelling(self):
        """GIVEN a files_sidecars mapping containing both whole-name and base-name sidecars
        WHEN sidecars_of runs
        THEN only whole-name .xmp and .acr entries are added with their disk spelling (Rule 29)."""
        xmp, acr = "D:/Lib/shoot-a/IMG_0001.ARW.xmp", "D:/Lib/shoot-a/img_0001.arw.ACR"
        self.assertNotEqual(xmp.lower()[-3:], acr.lower()[-3:])
        files = {P + ".xmp": xmp, SIDE: "D:/Lib/shoot-a/IMG_0001.xmp"}
        self.assertEqual(sidecars_of([self.rejecting("a", [])], P, files_sidecars=files), {P + ".xmp": xmp})
        both = {P + ".xmp": xmp, P + ".acr": acr}
        self.assertEqual(sidecars_of([self.rejecting("a", [])], P, files_sidecars=both), both)

    def test_files_scan_sidecar_also_recorded_is_one_entry_and_needs_a_rejecting_view(self):
        """GIVEN a whole-name sidecar present in both a catalog record and files_sidecars
        WHEN sidecars_of runs
        THEN the catalog spelling wins for a rejecting view and nothing is returned without one (Rule 29)."""
        double = P + ".xmp"
        files = {double: "D:/Lib/shoot-a/IMG_0001.ARW.xmp"}
        recorded = self.rejecting("a", [double], {double: "D:/Cat/IMG_0001.ARW.xmp"})
        self.assertEqual(sidecars_of([recorded], P, files_sidecars=files), {double: "D:/Cat/IMG_0001.ARW.xmp"})
        self.assertEqual(sidecars_of([view(picks={P: [0]})], P, files_sidecars=files), {})

    def test_prebuilt_indexes_are_used(self):
        """GIVEN a rejecting view with a sidecar and prebuilt empty or populated base_index maps
        WHEN sidecars_of runs
        THEN lookup uses the provided prebuilt index (Rule 29)."""
        v = self.rejecting("a", [SIDE])
        self.assertEqual(sidecars_of([v], P, {v.source: base_index([])}), {})
        self.assertEqual(sidecars_of([v], P, {v.source: base_index([SIDE])}), {SIDE: SIDE})


class PartlyRejectedTest(unittest.TestCase):
    def test_minus_one_not_every_image_is_listed_sorted(self):
        """GIVEN views with mixed -1 and non--1 picks on a path
        WHEN partly_rejected runs
        THEN those partly rejected paths are returned sorted with original spelling (Rule 24, Rule 30)."""
        v = view(source="C:/cats/b.lrcat", picks={P: [-1, 0], OTHER: [-1]},
                 orig={P: "D:/Lib/IMG_0001.ARW"})
        w = view(source="C:/cats/a.lrcat", picks={P: [None, -1]})
        self.assertEqual(partly_rejected([v, w]),
                         [("C:/cats/a.lrcat", P), ("C:/cats/b.lrcat", "D:/Lib/IMG_0001.ARW")])

    def test_old_state_view_is_not_listed(self):
        """GIVEN an old_state view with mixed -1 and 0 picks
        WHEN partly_rejected runs
        THEN it returns empty because old_states do not reject (Rule 24, Rule 30)."""
        self.assertEqual(partly_rejected([view(role="old_state", picks={P: [-1, 0]})]), [])

    def test_a_flag_through_the_relative_form_only_is_not_listed_but_counted(self):
        """GIVEN a view with a partial -1 flag in relative-only form and one in absolute form
        WHEN partly_rejected and relative_only_flags run
        THEN only the absolute one is listed and the relative-only one is counted (Rule 24, Rule 30)."""
        v = view(source="C:/cats/b.lrcat", picks={P: [-1, 0], OTHER: [-1, 0]}, absolute={OTHER})
        self.assertEqual(partly_rejected([v]), [("C:/cats/b.lrcat", OTHER)])
        self.assertEqual(relative_only_flags([v]), [("C:/cats/b.lrcat", 1)])

    def test_relative_only_flags_skip_views_without_such_a_path_and_old_states_and_sort(self):
        """GIVEN views with relative-only -1 flags, non--1 flags, absolute flags, and old_state role
        WHEN relative_only_flags runs
        THEN only non-old_state views with relative-only -1 flags are returned sorted by source (Rule 24, Rule 30)."""
        views = [view(source="C:/cats/b.lrcat", picks={P: [-1], OTHER: [-1, 0]}, absolute=set()),
                 view(source="C:/cats/a.lrcat", picks={P: [-1]}, absolute=set()),
                 view(source="C:/cats/c.lrcat", picks={P: [-1, 0]}),
                 view(source="C:/cats/d.lrcat", picks={P: [0]}, absolute=set()),
                 view(source="C:/cats/e.lrcat", role="old_state", picks={P: [-1]}, absolute=set())]
        self.assertEqual(relative_only_flags(views), [("C:/cats/a.lrcat", 1), ("C:/cats/b.lrcat", 2)])


class FreshTest(unittest.TestCase):
    def setUp(self):
        self.live = view(source="C:\\cats\\Live.lrcat", role="live", picks={P: [-1, None]})
        self.shoot = view(source="C:/cats/a.lrcat", picks={P: [None]})
        self.roles = {"c:/cats/live.lrcat": "live", "c:/cats/a.lrcat": "shoot"}
        self.kw = {"live_catalog": "c:/cats/LIVE.lrcat", "stale": [], "expected_roles": self.roles}

    def check(self, views=None, **over):
        check_fresh(views or [self.live, self.shoot], **{**self.kw, **over})

    def test_fresh_set_passes_whatever_the_spelling_of_the_live_path(self):
        """GIVEN fresh live and shoot catalog views with differing case or slash spelling of live_catalog
        WHEN check_fresh runs
        THEN it succeeds without raising StaleFlags (Rule 3, Rule 25)."""
        self.check()
        self.check(live_catalog="C:\\cats\\live.lrcat")

    def test_each_condition_refuses(self):
        """GIVEN each freshness, status, role, stale-root, and missing-flag fault alone
        WHEN check_fresh runs
        THEN StaleFlags is raised with the matching actionable cure (Rule 25)."""
        live = self.live
        unset = "set live_catalog to the working catalog"
        open_whole = "can open it whole"
        working = "names the working catalog"
        flags = "flags in Lightroom"
        self.assertEqual(len({unset, open_whole, working, flags}), 4)
        cases = {
            "no live_catalog": ({"live_catalog": None}, unset),
            "live view absent": ({"views": [self.shoot]}, "^run catalogs again: "),
            "live view source absent": ({"views": [live._replace(source="C:/cats/other.lrcat"), self.shoot]}, "^run catalogs again: "),
            "empty": ({"views": [live._replace(status="empty"), self.shoot]}, open_whole),
            "partial": ({"views": [live._replace(status="partial"), self.shoot]}, open_whole),
            "unreadable": ({"views": [live._replace(status="unreadable"), self.shoot]}, open_whole),
            "stale": ({"stale": ["C:/cats/LIVE.lrcat"]}, "^run catalogs again: "),
            "stale under disconnected root": (
                {"stale": ["C:/cats/LIVE.lrcat"], "live_stale_kind": "root_not_connected_now"},
                "connect the drive of the catalog root",
            ),
            "stale under non-directory root": (
                {"stale": ["C:/cats/LIVE.lrcat"], "live_stale_kind": "root_not_a_directory"},
                "restore the catalog root folder or update catalog_roots",
            ),
            "stale under removed root": (
                {"stale": ["C:/cats/LIVE.lrcat"], "live_stale_kind": "removed_root_catalog_changed"},
                "re-add its root to catalog_roots",
            ),
            "no image row": ({"views": [live._replace(picks={}, developed={}), self.shoot]}, working),
            "all picks None": ({"views": [live._replace(picks={P: [None, None]}), self.shoot]}, flags),
            "shoot role differs": ({"expected_roles": {**self.roles, "c:/cats/a.lrcat": "old_state"}}, "^run catalogs again: "),
            "old_state role differs": ({"views": [live, self.shoot._replace(role="old_state")]}, "^run catalogs again: "),
            "live role differs": ({"expected_roles": {**self.roles, "c:/cats/live.lrcat": "shoot"}}, "^run catalogs again: "),
            "unknown view": ({"views": [live, self.shoot, view(source="C:/cats/new.lrcat")]}, "^run catalogs again: "),
        }
        for name, (over, want) in cases.items():
            with self.subTest(name), self.assertRaisesRegex(StaleFlags, want) as caught:
                self.check(**over)
            if name == "stale under removed root":
                self.assertNotIn("excluded_catalogs", str(caught.exception))


class LatestViewsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.conn = store.connect(os.path.join(self.tmp.name, "work", "lrclean.sqlite"))
        self.addCleanup(self.conn.close)

    def scan(self, root="C:/cats"):
        return store.insert_row(self.conn, "scan", root=root, kind="catalogs", started="t",
                                finished="t", status="ok")

    def cat(self, scan_id, source, role="shoot", status="ok"):
        return store.insert_row(self.conn, "catalog", scan_id=scan_id, source_path=source,
                                role=role, status=status)

    def test_reads_only_the_latest_scan_of_a_root(self):
        """GIVEN two catalogs scans for the same root
        WHEN latest_views runs
        THEN only catalogs from the latest scan are returned (Rule 1)."""
        self.cat(self.scan(), "C:/cats/old.lrcat")
        self.cat(self.scan(), "C:/cats/new.lrcat")
        self.assertEqual([v.source for v in latest_views(self.conn, excluded_catalogs=[])],
                         ["C:/cats/new.lrcat"])

    def test_sets_role_status_excluded_and_the_record_and_image_sets(self):
        """GIVEN stored catalog, record, and image rows plus an excluded catalog path
        WHEN latest_views runs
        THEN role, status, excluded, photos, sidecars, absolute, picks, developed, and orig are populated accurately (Rule 2, Rule 24)."""
        cid = self.cat(self.scan(), "C:/cats/a.lrcat", role="live", status="partial")
        self.cat(self.scan("C:/more"), "C:/more/b.lrcat")
        rec = lambda path, orig, side: store.insert_row(
            self.conn, "record", catalog_id=cid, path_norm=path, path_orig=orig, via="x",
            ext="", capture_time="", is_sidecar=side)
        rec(P, "D:/Lib/shoot-a/IMG_0001.ARW", 0)
        rec(SIDE, "D:/Lib/shoot-a/IMG_0001.xmp", 1)
        third = "c:/third"
        for path, via, pick, dev in ((P, "absolute", -1, 0), (P, "absolute", 1, 1), (P, "relative", 0, None),
                                     (OTHER, "relative", None, 1), (third, "absolute", 0, None)):
            store.insert_row(self.conn, "image", catalog_id=cid, path_norm=path, via=via,
                             pick=pick, developed=dev)
        a, b = latest_views(self.conn, excluded_catalogs=["c:\\more\\B.lrcat"])
        self.assertEqual((a.source, a.role, a.status, a.excluded), ("C:/cats/a.lrcat", "live", "partial", False))
        self.assertTrue(b.excluded)
        self.assertEqual(a.photos, {P, OTHER, third})
        self.assertEqual(a.sidecars, {SIDE})
        self.assertEqual(a.absolute, {P, third})
        self.assertEqual(dict(a.absolute_images), {P: 2, third: 1})
        self.assertEqual(dict(b.absolute_images), {})
        self.assertEqual((a.picks, a.developed), ({P: [-1, 1, 0], OTHER: [None], third: [0]},
                                            {P: [0, 1, None], OTHER: [1], third: [None]}))
        self.assertEqual((a.orig[P], a.orig[SIDE], a.orig[OTHER]),
                         ("D:/Lib/shoot-a/IMG_0001.ARW", "D:/Lib/shoot-a/IMG_0001.xmp", OTHER))

    def test_works_without_the_file_and_hash_tables(self):
        """GIVEN a database whose file and hash tables are absent
        WHEN latest_views runs
        THEN it succeeds using only scan, catalog, record, and image tables (Rule 31)."""
        self.cat(self.scan(), "C:/cats/a.lrcat")
        self.conn.execute('DROP TABLE "file"')
        self.conn.execute('DROP TABLE "hash"')
        self.assertEqual(len(latest_views(self.conn, excluded_catalogs=[])), 1)


if __name__ == "__main__":
    unittest.main()
