import io
import os
import shutil
import tempfile
import time
import unittest
import zipfile

import numpy as np
from PIL import Image

from app import cameras
from app import toolpath as tp
from app.previews import PreviewError, Previews, pick_file, printer_host, read_sliced_file
from app.verifier import Photo

from .fakes import FakePrintGuard, WorkerCase

GCODE = b"""; HEADER_BLOCK_START
; max_z_height: 10.00
; HEADER_BLOCK_END
M83
G90
M73 P0 R20
; FEATURE: Custom
G1 X10 Y1 Z0.2 E5
M73 P10 R18
; FEATURE: Support
G1 Z2 F600
G0 X40 Y40
G1 X60 Y40 E0.8
G2 X80 Y40 I10 J0 E0.9
M73 P50 R10
; FEATURE: Outer wall
G1 Z10
G0 X100 Y100
G1 X140 Y100 E1.2 ; wall
G1 X140 Y140 E1.2
G1 X150 Y140 E-0.8
G1 X160 Y150
M73 P90 R2
; FEATURE: Prime tower
G1 X170 Y170 E0.5
; printable_area = 0x0,200x0,200x200,0x200
; printable_height = 250
"""


def sliced_file(path: str, plate: int = 2, gcode: bytes = GCODE) -> None:
    picture = io.BytesIO()
    Image.new("RGBA", (64, 64), (200, 50, 50, 255)).save(picture, format="PNG")
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(f"Metadata/plate_{plate}.gcode", gcode)
        archive.writestr(f"Metadata/plate_{plate}.png", picture.getvalue())
        archive.writestr("3D/3dmodel.model", "<model/>")


class Parse(unittest.TestCase):
    def test_reads_extrusion_features_and_progress(self):
        path = tp.parse_gcode(io.BytesIO(GCODE))
        kinds = path.kind.tolist()
        self.assertEqual(kinds.count(tp.SUPPORT) >= 3, True)  # one line plus the arc in pieces
        self.assertEqual(kinds.count(tp.PART), 2)  # the retract and the travel are not drawn
        self.assertEqual(kinds.count(tp.TOWER), 1)
        self.assertNotIn(tp.SKIP, kinds)  # the purge line under Custom is left out
        self.assertEqual(sorted(set(path.pct.tolist())), [10, 50, 90])
        self.assertEqual(path.bed, (0.0, 200.0, 0.0, 200.0))
        self.assertEqual(path.height, 10.0)
        self.assertEqual(path.z_at(60), 10.0)
        self.assertEqual(path.z_at(20), 2.0)
        self.assertTrue(path.has_support())
        arc = path.kind == tp.SUPPORT
        self.assertAlmostEqual(float(path.x1[arc].max()), 80.0, places=3)
        self.assertGreater(float(path.y1[arc].max()), 45.0)  # G2 from (60,40) round (70,40) bulges up to y=50

    def test_absolute_extrusion(self):
        gcode = b"M82\nG92 E0\n; FEATURE: Inner wall\nG1 X10 Y0 E1\nG1 X20 Y0 E2\nG1 X30 Y0 E1.5\nG92 E0\nG1 X40 Y0 E0.5\n"
        path = tp.parse_gcode(io.BytesIO(gcode))
        self.assertEqual(len(path), 3)

    def test_save_and_load(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        path = tp.parse_gcode(io.BytesIO(GCODE))
        path.save(os.path.join(folder, "t.npz"))
        again = tp.Toolpath.load(os.path.join(folder, "t.npz"))
        self.assertEqual(len(again), len(path))
        self.assertEqual(again.bed, path.bed)
        self.assertEqual(again.height, path.height)


def ORANGE(r, g, b):
    return (r > 110) & (r > g + 25) & (g > b + 25)


class Render(unittest.TestCase):
    @staticmethod
    def count(image, test):
        pixels = np.asarray(image).astype(int)
        return int(test(pixels[..., 0], pixels[..., 1], pixels[..., 2]).sum())

    def test_draws_printed_parts_supports_and_last_layers(self):
        path = tp.parse_gcode(io.BytesIO(GCODE))
        image = Image.open(io.BytesIO(tp.render(path, 60)))
        self.assertEqual(image.size, (640 * 2 + 6, 540 + 34))
        orange = self.count(image, ORANGE)
        red = self.count(image, lambda r, g, b: (r > 130) & (r > g + 60) & (b >= g))
        self.assertGreater(orange, 20)  # support, printed at 10 %
        self.assertGreater(red, 20)  # the wall at 50 % is the newest layer

    def test_nothing_printed_yet(self):
        path = tp.parse_gcode(io.BytesIO(GCODE))
        image = Image.open(io.BytesIO(tp.render(path, 0)))
        self.assertEqual(self.count(image, ORANGE), 0)

    def test_thumbnail(self):
        picture = io.BytesIO()
        Image.new("RGBA", (900, 700), (0, 0, 0, 0)).save(picture, format="PNG")
        image = Image.open(io.BytesIO(tp.thumbnail_jpeg(picture.getvalue())))
        self.assertEqual(image.format, "JPEG")
        self.assertLessEqual(max(image.size), 640)


class CameraView(unittest.TestCase):
    def test_presets_follow_the_printer_model(self):
        cases = {
            ("bambu", "H2C"): "bambu-h2", ("bambu", "H2D"): "bambu-h2", ("bambu", "X1C"): "bambu-x1",
            ("bambu", "P1S"): "bambu-p1", ("bambu", "P2S"): "bambu-p2", ("bambu", "A1"): "bambu-a1",
            ("bambu", "A1 mini"): "bambu-a1-mini", ("prusa", "Core One"): "prusa-core-one",
            ("prusa", "MK4S"): "prusa-mk4", ("prusa", "XL"): "prusa-xl", ("prusa", "MINI+"): "prusa-mini",
            ("klipper", "Voron"): "front-left-drop",
        }
        for (provider, model), preset in cases.items():
            with self.subTest(model=model):
                self.assertEqual(cameras.auto_preset({"provider": provider, "model": model}), preset)
        self.assertEqual(cameras.auto_preset(None), "front-left-drop")

    def test_resolve(self):
        h2c = {"provider": "bambu", "model": "H2C"}
        camera, preset = cameras.resolve({"preset": "auto"}, h2c)
        self.assertEqual(preset, "bambu-h2")
        self.assertTrue(camera.bed_drops)
        camera, preset = cameras.resolve({"preset": "prusa-mk4"}, h2c)
        self.assertEqual((preset, camera.bed_drops), ("prusa-mk4", False))
        camera, preset = cameras.resolve({"preset": "custom", "yaw": 10.0, "bed_drops": False}, h2c)
        self.assertEqual((preset, camera.yaw, camera.bed_drops, camera.hfov), ("custom", 10.0, False, cameras.PRESETS["bambu-h2"].camera.hfov))

    def test_the_camera_view_has_the_photo_shape_and_follows_the_sinking_bed(self):
        path = tp.parse_gcode(io.BytesIO(GCODE))
        camera = cameras.Camera(-60, 10, 30, 55, -15, 0, 76, -0.25, True)
        image = Image.open(io.BytesIO(tp.render(path, 60, camera=camera, crop=(0.1, 0, 0.8, 1), full_aspect=1.6)))
        self.assertEqual(image.size, (int(round(540 * 1.6 * 0.8)) + 640 + 6, 540 + 34))
        sinking = tp._pinhole(camera, np.array([[100.0, 100.0, 0.0]]), 50.0, 1.6, (0, 0, 1, 1), (100, 100))
        fixed = tp._pinhole(cameras.Camera(-60, 10, 30, 55, -15, 0, 76, -0.25, False), np.array([[100.0, 100.0, 0.0]]), 50.0, 1.6, (0, 0, 1, 1), (100, 100))
        self.assertGreater(sinking[1][0], fixed[1][0])  # a plate 50 mm further down shows lower in the picture


class Files(unittest.TestCase):
    def test_pick_file(self):
        names = ["Hose adapter_Plate 1.gcode.3mf", "Cube.gcode.3mf", "timelapse",
                 "Base + Roller 1 + Roller shaft ....gcode.3mf"]
        self.assertEqual(pick_file(names, "Hose adapter_Plate 1"), names[0])
        self.assertEqual(pick_file(names, "Cube.gcode.3mf"), "Cube.gcode.3mf")
        self.assertEqual(pick_file(names, "Base + Roller 1 + Roller shaft ..."), names[3])
        self.assertIsNone(pick_file(names, "/data/Metadata/plate_1.gcode"))
        self.assertIsNone(pick_file(names, "timelapse"))
        self.assertIsNone(pick_file(names, ""))

    def test_read_sliced_file(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        sliced_file(os.path.join(folder, "a.3mf"))
        path, picture = read_sliced_file(os.path.join(folder, "a.3mf"))
        self.assertTrue(path.has_support())
        self.assertEqual(Image.open(io.BytesIO(picture)).format, "JPEG")
        with zipfile.ZipFile(os.path.join(folder, "b.3mf"), "w") as archive:
            archive.writestr("3D/3dmodel.model", "<model/>")
        with self.assertRaisesRegex(PreviewError, "no sliced plate"):
            read_sliced_file(os.path.join(folder, "b.3mf"))
        with open(os.path.join(folder, "c.3mf"), "wb") as fh:
            fh.write(b"not a zip")
        with self.assertRaisesRegex(PreviewError, "not a valid 3mf"):
            read_sliced_file(os.path.join(folder, "c.3mf"))

    def test_printer_host(self):
        self.assertEqual(printer_host({"provider": "bambu", "config": {"host": "192.168.1.5"}}), "192.168.1.5")
        self.assertIsNone(printer_host({"provider": "klipper", "config": {"host": "x"}}))
        self.assertIsNone(printer_host(None))


class FakeFiles:
    def __init__(self, folder, fail=None):
        self.folder = folder
        self.fail = fail
        self.fetched = []

    def names(self):
        if self.fail:
            raise PreviewError(self.fail)
        return ["Job A.gcode.3mf", "Other.gcode.3mf", "timelapse"]

    def newest(self, names):
        return None

    def fetch(self, name, path, limit=0):
        self.fetched.append(name)
        sliced_file(path)
        return os.path.getsize(path)


class Cache(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="pgai-preview-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.files = FakeFiles(self.dir)
        self.previews = Previews(self.dir, make_files=lambda host, code: self.files)

    def test_fetches_once_and_draws(self):
        photos = self.previews.photos("p1", "10.0.0.5", "Job A", "12345678", 60)
        self.assertEqual([p.name for p in photos], ["expected", "finished"])
        self.assertIn("Supports are drawn in orange", photos[0].caption)
        self.assertEqual(Image.open(io.BytesIO(photos[0].jpeg)).format, "JPEG")
        self.assertEqual(self.previews.status("p1")["state"], "ready")
        self.previews.prefetch("p1", "10.0.0.5", "Job A", "12345678")
        self.previews.photos("p1", "10.0.0.5", "Job A", "12345678", 70)
        self.assertEqual(self.files.fetched, ["Job A.gcode.3mf"])
        fresh = Previews(self.dir, make_files=lambda host, code: self.files)
        self.assertEqual(len(fresh.photos("p1", "10.0.0.5", "Job A", "12345678", 80)), 2)
        self.assertEqual(self.files.fetched, ["Job A.gcode.3mf"])  # read back from data/models

    def test_errors_leave_no_preview(self):
        self.files.fail = "the printer refused the access code (530 Login incorrect.)"
        self.assertEqual(self.previews.photos("p1", "10.0.0.5", "Job A", "bad", 60), [])
        status = self.previews.status("p1")
        self.assertEqual(status["state"], "error")
        self.assertIn("refused", status["error"])

    def test_unknown_job_file(self):
        self.assertEqual(self.previews.photos("p1", "10.0.0.5", "Job B", "12345678", 60), [])
        self.assertIn("no sliced file", self.previews.status("p1")["error"])

    def test_nothing_without_code_or_progress(self):
        self.assertEqual(self.previews.photos("p1", "10.0.0.5", "Job A", "", 60), [])
        self.assertEqual(self.previews.photos("p1", "10.0.0.5", "Job A", "12345678", None), [])
        self.assertEqual(self.files.fetched, [])


class FakePreviews:
    def __init__(self):
        self.prefetched = []
        self.asked = []

    def prefetch(self, printer_id, host, job, code):
        self.prefetched.append((printer_id, host, job, code))

    def photos(self, printer_id, host, job, code, progress, camera=None, crop=None, reference=None, wait_s=90.0):
        self.asked.append((printer_id, job, progress, camera, crop, reference))
        return [Photo("expected", b"drawing", "a drawing of the sliced print")]

    def status(self, printer_id):
        return {"state": "ready", "job": "Benchy"}


class WorkerPreview(WorkerCase):
    settings_patch = {"printer_codes": {"p1": "12345678"}}

    def setUp(self):
        super().setUp()
        self.pg.printers_list[0]["config"] = {"host": "10.0.0.5", "serial": "X"}
        self.previews = FakePreviews()
        self.worker.previews = self.previews

    def alert(self):
        self.worker.tick()
        self.clock.advance(30)
        self.pg.add_alert("m1", self.clock.t)
        self.clock.advance(30)
        self.worker.tick()

    def test_a_running_print_is_prefetched(self):
        self.worker.tick()
        self.assertEqual(self.previews.prefetched[0], ("p1", "10.0.0.5", "Benchy", "12345678"))

    def test_the_drawing_goes_to_claude_and_into_the_log(self):
        self.alert()
        photos, prompt, _ = self.ai.calls[0]
        self.assertEqual([p.name for p in photos], ["alert", "current", "expected"])
        self.assertIn("comes from the sliced print file", prompt)
        printer_id, job, progress, camera, crop, reference = self.previews.asked[0]
        self.assertEqual((printer_id, job, progress), ("p1", "Benchy", 40.0))
        self.assertEqual(camera, cameras.PRESETS["bambu-h2"].camera)
        self.assertEqual(crop, (0.1, 0.0, 0.8, 1.0))
        self.assertEqual(reference, b"current-c1")
        self.assertIn("expected", self.checks()[0]["images"])
        self.assertEqual(self.worker.status()["monitors"][0]["preview"]["state"], "ready")
        self.assertTrue(self.worker.status()["monitors"][0]["code_set"])

    def test_no_code_no_drawing(self):
        self.settings.update({"printer_codes": {"p1": None}})
        self.alert()
        self.assertEqual(self.previews.prefetched, [])
        self.assertEqual([p.name for p in self.ai.calls[0][0]], ["alert", "current"])
        self.assertNotIn("comes from the sliced print file", self.ai.calls[0][1])

    def test_preview_can_be_switched_off(self):
        self.settings.update({"model_preview": False})
        self.alert()
        self.assertEqual(self.previews.asked, [])

    def test_other_printers_get_no_drawing(self):
        self.pg.printers_list[0]["provider"] = "klipper"
        self.alert()
        self.assertEqual(self.previews.asked, [])

    def test_a_failing_preview_does_not_stop_the_check(self):
        def broken(*args, **kwargs):
            raise RuntimeError("boom")

        self.previews.photos = broken
        self.alert()
        self.assertEqual(self.checks()[0]["verdict"], "ok")

    def test_test_ai_includes_the_drawing(self):
        check = self.worker.test_ai("m1")
        self.assertEqual(check["images"], ["current", "expected"])


if __name__ == "__main__":
    unittest.main()
