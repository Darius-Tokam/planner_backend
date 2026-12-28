import os
import subprocess
import sys
import tempfile
from pathlib import Path


def local_database():
    # Keep the directory alive in the parent until Windows releases all worker handles.
    if len(sys.argv) == 2:
        with tempfile.TemporaryDirectory(prefix="planner-mail-") as temp:
            rc = subprocess.run(
                [sys.executable, str(Path(sys.argv[0]).resolve()), sys.argv[1], temp]
            ).returncode
        raise SystemExit(rc)
    folder = Path(sys.argv[2]).resolve()
    if (
        folder.parent != Path(tempfile.gettempdir()).resolve()
        or not folder.name.startswith("planner-mail-")
        or any(folder.iterdir())
    ):
        raise SystemExit("Expected a new, isolated temporary directory.")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    os.chdir(Path(__file__).resolve().parents[1])
    from cryptography.fernet import Fernet

    os.environ.update(
        LLM_PROVIDER="openai",
        OPENAI_MODEL="gpt-5.5",
        LIRE_OMBRE="0",
        JUGEMENT_REPLI_LLM="0",
        MAIL_ENABLE_AUTO="0",
        MAIL_ENCRYPTION_KEY=Fernet.generate_key().decode(),
        DATABASE_URL="sqlite:///" + (folder / "courriels.sqlite3").as_posix(),
        DEBUG="True",
        DJANGO_SETTINGS_MODULE="planner.settings",
    )
    import django
    from django.conf import settings
    from django.core.management import call_command

    db = settings.DATABASES["default"]
    if (
        db["ENGINE"] != "django.db.backends.sqlite3"
        or Path(db["NAME"]).resolve() != folder / "courriels.sqlite3"
    ):
        raise SystemExit("Refusing to use a non-test database.")
    db.setdefault("OPTIONS", {}).update(timeout=35, transaction_mode="IMMEDIATE")
    django.setup()
    call_command("migrate", verbosity=0, interactive=False, skip_checks=True)
