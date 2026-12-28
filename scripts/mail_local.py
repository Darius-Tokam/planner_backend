"""Local pilot. Use dedicated test accounts only. Never pass credentials as arguments."""

import argparse
import asyncio
import getpass
import json
import logging
import os
import secrets
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from socketserver import ThreadingMixIn
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

ROOT = Path(__file__).resolve().parents[1]


class Server(ThreadingMixIn, WSGIServer):
    daemon_threads = True


class Quiet(WSGIRequestHandler):
    def log_message(self, *args):
        # Never print authorization codes or the OAuth state.
        pass


def mail_worker(stop):
    from django.db import connections

    from courriels.worker import tick

    while not stop.wait(3):
        try:
            tick()
        except Exception as e:  # noqa: BLE001 - isolate each poll and avoid logging credentials
            print("Synchronisation interrompue.", type(e).__name__)
        finally:
            connections.close_all()


def runtime_worker(stop):
    from dbos import DBOS, SetWorkflowID
    from django.db import connections

    from core.models import AgentInvocation
    from services.agent_runtime.workflow import configure_agent, run_invocation

    DBOS(
        config={
            "name": "mail-local",
            "system_database_url": os.environ["DBOS_SYSTEM_DATABASE_URL"],
            "enable_otlp": False,
            "application_version": "local",
            "executor_id": "local",
            "log_level": "ERROR",
        }
    )
    configure_agent()
    DBOS.launch()
    loop = asyncio.new_event_loop()

    async def run(pk):
        with SetWorkflowID(f"local-{pk}"):
            return await run_invocation(str(pk))

    try:
        while not stop.wait(0.4):
            for pk in AgentInvocation.objects.filter(
                status="queued", run__status="queued"
            ).values_list("pk", flat=True):
                loop.run_until_complete(run(pk))
            connections.close_all()
    finally:
        loop.close()
        DBOS.destroy()


def google_web_client(filename):
    """Use only the Web export matching this pilot, never an installed/production client."""
    try:
        path = Path(filename.strip('"')).expanduser()
        if not path.is_file() or path.stat().st_size > 64 * 1024:
            raise ValueError
        client = json.loads(path.read_text(encoding="utf-8-sig"))["web"]
        redirects = client["redirect_uris"]
        if (
            not isinstance(redirects, list)
            or "http://localhost:8000/api/mail/oauth/gmail/" not in redirects
        ):
            raise ValueError
        pair = client["client_id"], client["client_secret"]
        if not all(isinstance(value, str) and value.strip() for value in pair):
            raise ValueError
        return pair
    except (OSError, ValueError, KeyError, TypeError):
        raise SystemExit(
            "Vérifie le fichier JSON du client Web et son adresse de retour Gmail locale."
        ) from None


def run(args, folder):
    from cryptography.fernet import Fernet
    from dotenv import dotenv_values

    os.chdir(ROOT)
    sys.path.insert(0, str(ROOT))
    # Explicitly isolate all services from the normal development and production databases.
    env = os.environ
    env.update(
        DEBUG="True",
        DJANGO_SETTINGS_MODULE="planner.settings",
        PYTHON_DOTENV_DISABLED="1",
        ALLOWED_HOSTS="localhost,127.0.0.1",
        CORS_ALLOWED_ORIGINS="http://localhost:5173",
        DATABASE_URL="sqlite:///" + (folder / "pilot.sqlite3").as_posix(),
        DBOS_SYSTEM_DATABASE_URL="sqlite:///"
        + (folder / "workflow.sqlite3").as_posix(),
        PLANNER_RUNTIME_DEFAULT=args.engine,
        PLANNER_V3_USER_IDS="",
        SECRET_KEY=secrets.token_urlsafe(45),
        MAIL_PUBLIC_URL="http://localhost:8000/api/mail",
        MAIL_GMAIL_TOPIC="",
        MAIL_ENABLE_AUTO="0",
        MAIL_ENCRYPTION_KEY=Fernet.generate_key().decode(),
        LLM_PROVIDER="openai",
        LIRE_OMBRE="0",
        JUGEMENT_REPLI_LLM="0",
    )
    if not args.check and not (
        env.get("OPENAI_API_KEY_FILE") or env.get("OPENAI_API_KEY")
    ):
        for path in (ROOT / ".env", ROOT.parent / "planner_backend" / ".env"):
            source = dotenv_values(path).get("OPENAI_API_KEY_FILE")
            if source:
                env["OPENAI_API_KEY_FILE"] = str(
                    (path.parent / Path(source).expanduser()).resolve()
                )
                break
    if args.check:
        env["OPENAI_API_KEY_FILE"] = ""
        env["OPENAI_API_KEY"] = ""
    linked = 0
    for provider in ["GMAIL", "OUTLOOK"]:
        k = "MAIL_" + provider + "_CLIENT_"
        if provider == "GMAIL" and args.google_json:
            env[k + "ID"], env[k + "SECRET"] = google_web_client(args.google_json)
        elif args.check:
            env[k + "ID"] = env[k + "SECRET"] = "fixture"
        elif provider not in args.provider:
            env[k + "ID"] = env[k + "SECRET"] = ""
        elif not env.get(k + "ID") or not env.get(k + "SECRET"):
            if not sys.stdin.isatty():
                raise SystemExit("Ouvre un terminal pour la saisie privée.")
            client = input(f"{provider} · ID du client (Entrée pour ignorer) ").strip()
            env[k + "ID"] = client
            env[k + "SECRET"] = (
                getpass.getpass(f"{provider} · Secret du client (masqué) ").strip()
                if client
                else ""
            )
        linked += int(bool(env[k + "ID"] and env[k + "SECRET"]))
    if not linked:
        raise SystemExit("Configure au moins un fournisseur.")
    import django
    from django.conf import settings
    from django.core.management import call_command
    from django.core.wsgi import get_wsgi_application

    if not args.check and not settings.OPENAI_API_KEY:
        raise SystemExit("Configure OPENAI_API_KEY_FILE avant de lancer le pilote.")
    db = settings.DATABASES["default"]
    if (
        db["ENGINE"] != "django.db.backends.sqlite3"
        or Path(db["NAME"]).resolve() != folder / "pilot.sqlite3"
    ):
        raise SystemExit("Base de test non isolée.")
    db.setdefault("OPTIONS", {}).update(timeout=35, transaction_mode="IMMEDIATE")
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    settings.MEDIA_ROOT = folder / "media"
    settings.CACHES = {
        "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}
    }
    django.setup()
    logging.disable(logging.WARNING)
    call_command("migrate", verbosity=0, interactive=False, skip_checks=True)
    from courriels.providers import config

    if args.check:
        from urllib.parse import parse_qs, urlsplit

        from django.contrib.auth.models import User
        from django.utils import timezone
        from rest_framework.test import APIClient

        user = User.objects.create_user("mail-check")
        user.profile.ai_consent_at = timezone.now()
        user.profile.is_anonymous = False
        user.profile.save()
        client = APIClient(HTTP_HOST="localhost")
        client.force_authenticate(user)
        for provider in ("gmail", "outlook"):
            if provider.upper() not in args.provider:
                continue
            url = config(provider)["redirect_uri"]
            assert url == f"http://localhost:8000/api/mail/oauth/{provider}/"
            response = client.post(
                "/api/mail/connections/start/", {"provider": provider}, format="json"
            )
            assert response.status_code == 200
            target = urlsplit(response.json()["url"])
            params = parse_qs(target.query)
            host = (
                "accounts.google.com"
                if provider == "gmail"
                else "login.microsoftonline.com"
            )
            assert target.scheme == "https" and target.hostname == host
            assert params["client_id"] == [config(provider)["client_id"]]
            assert params["redirect_uri"] == [url] and "client_secret" not in params
            assert params["code_challenge_method"] == ["S256"]
            assert params["state"] and params["code_challenge"]
            if provider == "gmail":
                assert params["scope"] == [
                    "https://www.googleapis.com/auth/gmail.readonly"
                ]
            else:
                assert set(params["scope"][0].split()) == {
                    "offline_access",
                    "https://graph.microsoft.com/Mail.Read",
                    "https://graph.microsoft.com/User.Read",
                }
            assert (
                client.get(
                    f"/api/mail/oauth/{provider}/", {"error": "access_denied"}
                ).status_code
                == 303
            )
            from courriels.models import Connection

            assert not Connection.objects.exists()
            source = (
                "client local"
                if provider == "gmail" and args.google_json
                else "identifiants fictifs"
            )
            print("Demande OAuth et retour sans autorisation vérifiés", url, source)
        return
    settings.DEBUG_PROPAGATE_EXCEPTIONS = True
    stop = threading.Event()
    with make_server(
        "127.0.0.1",
        8000,
        get_wsgi_application(),
        server_class=Server,
        handler_class=Quiet,
    ) as server:
        print(
            "Serveur local prêt. Ouvre http://localhost:5173 dans une fenêtre privée. Ctrl+C arrête cette session.",
            flush=True,
        )
        threads = [
            threading.Thread(target=fn, args=(stop,), daemon=True)
            for fn in (
                [mail_worker, runtime_worker] if args.engine == "v3" else [mail_worker]
            )
        ]
        for thread in threads:
            thread.start()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
            for thread in threads:
                thread.join(timeout=5)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--engine", choices=["v2", "v3"], default="v3")
    parser.add_argument("--check", action="store_true")
    parser.add_argument(
        "--google-json",
        help="Chemin du client Web de test téléchargé depuis Google Cloud",
    )
    parser.add_argument(
        "--provider", choices=["gmail", "outlook", "both"], default="both"
    )
    parser.add_argument("--session-dir", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.google_json:
        if args.provider == "outlook":
            parser.error("--google-json demande Gmail")
        args.google_json = str(Path(args.google_json).expanduser().resolve())
    args.provider = (
        {"GMAIL", "OUTLOOK"} if args.provider == "both" else {args.provider.upper()}
    )
    if args.session_dir:
        folder = Path(args.session_dir).resolve()
        if (
            folder.parent != Path(tempfile.gettempdir()).resolve()
            or not folder.name.startswith("planner-local-")
            or any(folder.iterdir())
        ):
            raise SystemExit("Dossier de session non valide.")
        run(args, folder)
    else:
        with tempfile.TemporaryDirectory(prefix="planner-local-") as folder:
            try:
                raise SystemExit(
                    subprocess.call(
                        [
                            sys.executable,
                            str(Path(__file__).resolve()),
                            *sys.argv[1:],
                            "--session-dir",
                            folder,
                        ]
                    )
                )
            except KeyboardInterrupt:
                pass
