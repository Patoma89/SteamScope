import os
import csv
import time
import tempfile
import unittest
from core.exporters import escribir_csv
from core.config import limpiar_cache_imagenes, podar_cache_imagenes


class TestExportersAndMaintenance(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp_dir.cleanup()

    def test_escribir_csv_with_accents_and_quotes(self):
        file_path = os.path.join(self.tmp_dir.name, "test_export.csv")
        cabeceras = ["AppID", "Título", "Precio USD", "Estado Backlog"]
        filas = [
            ["1091500", "Cyberpunk 2077: Phantom Liberty", "$29.99", "🏆 Viciado (+20 hs)"],
            ["1245620", "Elden Ring, \"Edición Deluxe\"", "$47.99", "💤 Sin estrenar (0 hs)"],
        ]
        escribir_csv(file_path, cabeceras, filas)
        self.assertTrue(os.path.exists(file_path))

        # Leer asegurando que decodifica utf-8-sig
        with open(file_path, mode="r", encoding="utf-8-sig") as f:
            reader = list(csv.reader(f))
            self.assertEqual(len(reader), 3)
            self.assertEqual(reader[0], cabeceras)
            self.assertEqual(reader[1][1], "Cyberpunk 2077: Phantom Liberty")
            self.assertEqual(reader[2][1], "Elden Ring, \"Edición Deluxe\"")
            self.assertEqual(reader[2][3], "💤 Sin estrenar (0 hs)")

    def test_limpiar_cache_imagenes_runs_safely(self):
        borrados, mb = limpiar_cache_imagenes()
        self.assertIsInstance(borrados, int)
        self.assertIsInstance(mb, float)
        self.assertGreaterEqual(borrados, 0)
        self.assertGreaterEqual(mb, 0.0)

    def test_podar_cache_imagenes_enforces_size_and_age_limits(self):
        now = time.time()
        cache_dir = os.path.join(self.tmp_dir.name, "cache_prune")
        os.makedirs(cache_dir, exist_ok=True)

        old_expired = os.path.join(cache_dir, "old_expired.jpg")
        older_keep = os.path.join(cache_dir, "older_keep.jpg")
        newest = os.path.join(cache_dir, "newest.jpg")

        with open(old_expired, "wb") as f:
            f.write(b"a" * (200 * 1024))
        with open(older_keep, "wb") as f:
            f.write(b"b" * (600 * 1024))
        with open(newest, "wb") as f:
            f.write(b"c" * (600 * 1024))

        os.utime(old_expired, (now - 60 * 86400, now - 60 * 86400))
        os.utime(older_keep, (now - 5 * 86400, now - 5 * 86400))
        os.utime(newest, (now - 1 * 86400, now - 1 * 86400))

        borrados, mb = podar_cache_imagenes(max_mb=0.8, max_age_days=45, cache_dir=cache_dir)
        self.assertEqual(borrados, 2)
        self.assertGreater(mb, 0.7)
        self.assertFalse(os.path.exists(old_expired))
        self.assertFalse(os.path.exists(older_keep))
        self.assertTrue(os.path.exists(newest))


if __name__ == "__main__":
    unittest.main()
