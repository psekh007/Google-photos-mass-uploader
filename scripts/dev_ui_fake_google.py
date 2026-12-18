"""Start the Photo Mover UI against the built-in fake Google (no real account, no Keychain).

Usage (from the repository root):
    PHOTOMOVER_HOME=/tmp/pm-dev uv run python scripts/dev_ui_fake_google.py 8765
then open the printed http://127.0.0.1:8765/?t=... address. "Sign in" completes instantly
against the fake. Use a throwaway PHOTOMOVER_HOME so your real ledger is never touched.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # the repo root

os.environ.setdefault("PHOTOMOVER_MEMORY_KEYRING", "1")  # tokens in memory only (not on a Mac)
if sys.platform == "darwin":
    import keyring
    from keyring.backend import KeyringBackend

    class _Mem(KeyringBackend):
        priority = 100  # type: ignore[assignment]
        d: dict = {}

        def get_password(self, s, u):
            return self.d.get((s, u))

        def set_password(self, s, u, p):
            self.d[(s, u)] = p

        def delete_password(self, s, u):
            self.d.pop((s, u), None)

    keyring.set_keyring(_Mem())

from photomover.fakeapi import FakeGoogle  # noqa: E402

fake = FakeGoogle(email="tester@studentrelief.ca").start()
os.environ["PHOTOMOVER_FAKE_GOOGLE"] = fake.url
from photomover.__main__ import main  # noqa: E402

sys.exit(main(["--no-browser", "--port", sys.argv[1] if len(sys.argv) > 1 else "8765"]))
