import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import observe
import worker


class Watch(unittest.TestCase):
    def test_gate(self):
        with tempfile.TemporaryDirectory() as t, patch.object(worker, "MODE", Path(t) / "pulse.json"):
            self.assertIsNone(observe.active())
            for mode, pin in [("live", "a"*64), ("demo", ".."), ("demo", None)]:
                worker.MODE.write_text(json.dumps(dict(mode=mode, pin=pin)))
                self.assertIsNone(observe.active())
            worker.MODE.write_text(json.dumps(dict(mode="demo", pin="a"*64)))
            self.assertEqual(observe.active(), "a"*64)
            with patch.object(observe.time, "time", return_value=worker.MODE.stat().st_mtime+100):
                self.assertIsNone(observe.active())
