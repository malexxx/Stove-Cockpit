import unittest

from config import TELEMETRY_COLUMNS
from database import get_db, init_all_databases
from src.calibration.nobis_calibration import compute_pellet_rate_kg_h, compute_useful_power_w

REMOVED_NULL_COLUMNS = (
    "temp_board_ntc",
    "exhaust_target_rpm",
    "flame_light_idx",
    "auger_on_time_s",
    "auger_cycle_s",
    "auger_duty_pct",
)


class TestCollectorMapping(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_all_databases()

    def test_pellet_rate_unified_imq_curve(self):
        self.assertAlmostEqual(compute_pellet_rate_kg_h(5, 0), 0.450, places=3)
        self.assertAlmostEqual(compute_pellet_rate_kg_h(5, 1), 0.860, places=3)
        self.assertAlmostEqual(compute_pellet_rate_kg_h(5, 7), 2.160, places=3)
        self.assertAlmostEqual(compute_pellet_rate_kg_h(5, 8), 2.350, places=3)
        self.assertEqual(compute_pellet_rate_kg_h(0, 4), 0.0)
        self.assertAlmostEqual(compute_useful_power_w(5, 1), 3800.0, places=1)
        self.assertAlmostEqual(compute_useful_power_w(5, 7), 9500.0, places=1)

    def test_six_null_columns_definitively_removed(self):
        for col in REMOVED_NULL_COLUMNS:
            self.assertNotIn(col, TELEMETRY_COLUMNS)

        conn = get_db("agua_cloud")
        try:
            db_cols = {row["name"] for row in conn.execute("PRAGMA table_info(telemetry)").fetchall()}
            for col in REMOVED_NULL_COLUMNS:
                self.assertNotIn(col, db_cols)
        finally:
            conn.close()

    def test_no_id_1_to_27_in_agua_cloud_db(self):
        conn = get_db("agua_cloud")
        try:
            count = conn.execute("SELECT COUNT(*) FROM telemetry WHERE id BETWEEN 1 AND 27").fetchone()[0]
            self.assertEqual(count, 0)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
