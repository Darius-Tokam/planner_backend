"""Read-only provider clients. Never persist response bodies or include URLs in errors."""

import base64
import hashlib
import json
import os
import re
import secrets
from datetime import datetime, timedelta
from datetime import timezone as tz
from email.utils import parseaddr, parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import quote, urlencode, urlsplit

import requests
from cryptography.fernet import Fernet, InvalidToken
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .models import Connection, LinkRequest

GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
GRAPH = "https://graph.microsoft.com/v1.0/me"
MS = "https://login.microsoftonline.com/common/oauth2/v2.0/"
CONFIG = {
    "gmail": (
        "https://accounts.google.com/o/oauth2/v2/auth",
        "https://oauth2.googleapis.com/token",
        "https://www.googleapis.com/auth/gmail.readonly",
    ),
    "outlook": (
        MS + "authorize",
        MS + "token",
        "offline_access https://graph.microsoft.com/Mail.Read https://graph.microsoft.com/User.Read",
    ),
}


class Problem(Exception):
    def __init__(self, reason, status=400, delay=60):
        self.reason, self.status, self.delay = reason, status, delay
        super().__init__(reason)


def cipher():
    try:
        return Fernet(os.environ["MAIL_ENCRYPTION_KEY"].encode())
    except (ValueError, KeyError, TypeError):
        raise Problem(
            "La protection des accès courriel doit être configurée.", 503
        ) from None


def seal(value):
    return cipher().encrypt(json.dumps(value).encode()).decode()


def unseal(value):
    try:
        return json.loads(cipher().decrypt(value.encode()))
    except InvalidToken:
        raise Problem("Accès illisible. Reconnecte cette boîte.", 401) from None


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, default=str).encode()
    ).hexdigest()


def account_allowed(provider, user_id):
    """Gate the production pilot by authenticated Planner account, never by request data."""
    if provider != "gmail":
        return True
    rollout = os.getenv("MAIL_GMAIL_PILOT_IDS")
    if rollout is None:
        # Local test clients have their own Google project. Fail closed on Railway.
        return not os.getenv("RAILWAY_ENVIRONMENT_ID")
    return rollout == "all" or (user_id is not None and str(user_id) in rollout.split(","))


def require_account(provider, user_id):
    if not account_allowed(provider, user_id):
        raise Problem("Gmail n’est pas encore disponible pour ce compte Planner.", 403)


def config(provider):
    if provider not in CONFIG:
        raise Problem("Fournisseur inconnu.")
    prefix = "MAIL_" + provider.upper()
    client = os.getenv(prefix + "_CLIENT_ID")
    secret = os.getenv(prefix + "_CLIENT_SECRET")
    root = os.getenv("MAIL_PUBLIC_URL", "").rstrip("/")
    from django.conf import settings

    local = settings.DEBUG and root == "http://localhost:8000/api/mail"
    parsed = urlsplit(root)
    if not (
        client
        and secret
        and parsed.hostname
        and not parsed.username
        and not parsed.password
        and not parsed.query
        and not parsed.fragment
        and (parsed.scheme == "https" or local)
    ):
        raise Problem("Connexion non configurée sur ce serveur.", 503)
    return dict(
        client_id=client,
        client_secret=secret,
        redirect_uri=root + "/oauth/" + provider + "/",
    )


def api(method, url, token=None, **opts):
    headers = opts.pop("headers", {})
    if token:
        headers["Authorization"] = "Bearer " + token
    try:
        with requests.request(
            method,
            url,
            headers=headers,
            timeout=(5, 20),
            allow_redirects=False,
            stream=True,
            **opts,
        ) as response:
            code = response.status_code
            if code in (401, 403):
                raise Problem(
                    "Accès refusé. Reconnecte la boîte ou consulte ton établissement.",
                    401,
                )
            if code in (404, 410):
                raise Problem("Message ou historique indisponible.", code)
            if code == 429 or code >= 500:
                retry = response.headers.get("Retry-After", "60")
                raise Problem(
                    "Fournisseur temporairement indisponible.",
                    503,
                    min(86400, int(retry)) if retry.isdigit() else 60,
                )
            if not 200 <= code < 300:
                raise Problem("Autorisation refusée ou requête incompatible.", 400)
            data = bytearray()
            for chunk in response.iter_content(65536):
                data.extend(chunk)
                if len(data) > 16_000_000:
                    raise Problem("Message trop volumineux pour une analyse sûre.", 413)
            return json.loads(data) if data else {}
    except (requests.RequestException, ValueError):
        raise Problem(
            "Fournisseur injoignable. Nouvelle tentative prévue.", 503
        ) from None


def begin(user, provider, target=None):
    require_account(provider, user.pk)
    conf = config(provider)
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .decode()
        .rstrip("=")
    )
    if (
        target
        and not Connection.objects.filter(
            user=user, provider=provider, pk=target
        ).exists()
    ):
        raise Problem("Boîte inconnue.", 404)
    LinkRequest.objects.create(
        state_hash=digest(state),
        user=user,
        provider=provider,
        target=target,
        verifier=seal(verifier),
        expires=timezone.now() + timedelta(minutes=10),
    )
    fields = dict(
        client_id=conf["client_id"],
        redirect_uri=conf["redirect_uri"],
        response_type="code",
        scope=CONFIG[provider][2],
        state=state,
        code_challenge=challenge,
        code_challenge_method="S256",
        prompt="select_account",
    )
    if provider == "gmail":
        fields.update(access_type="offline", prompt="select_account consent")
    return CONFIG[provider][0] + "?" + urlencode(fields)


def finish(provider, state, code):
    with transaction.atomic():
        link = (
            LinkRequest.objects.select_for_update()
            .filter(
                state_hash=digest(state), provider=provider, expires__gt=timezone.now()
            )
            .first()
        )
        if not link:
            raise Problem("Demande expirée ou refusée.")
        link.delete()
    if not code:
        raise Problem("Demande expirée ou refusée.")
    require_account(provider, link.user_id)
    if not link.user.profile.ai_consent_at or link.user.profile.is_anonymous:
        raise Problem("Vérifie ton consentement dans Planner.", 403)
    tokens = api(
        "POST",
        CONFIG[provider][1],
        data=dict(
            config(provider),
            code=code,
            grant_type="authorization_code",
            code_verifier=unseal(link.verifier),
        ),
    )
    if not tokens.get("refresh_token") or not tokens.get("access_token"):
        raise Problem("L’accès en arrière-plan a été refusé.")
    if provider == "gmail":
        identity = address = api("GET", GMAIL + "/profile", tokens["access_token"])[
            "emailAddress"
        ].lower()
    else:
        profile = api(
            "GET",
            GRAPH,
            tokens["access_token"],
            params={"$select": "id,mail,userPrincipalName"},
        )
        identity = profile["id"]
        address = (profile.get("mail") or profile["userPrincipalName"]).lower()
    with transaction.atomic():
        query = Connection.objects.select_for_update().filter(
            user=link.user, provider=provider
        )
        existing = query.filter(identity=identity).first()
        if link.target and (not existing or existing.pk != link.target):
            raise Problem("Le compte choisi ne correspond pas à cette boîte.")
        if existing and not link.target:
            raise Problem("Compte déjà lié. Utilise Reconnecter.")
        box = existing or Connection(
            user=link.user, provider=provider, identity=identity
        )
        box.address = address
        box.credential = seal(tokens["refresh_token"])
        box.error = ""
        box.due = timezone.now()
        if existing:
            box.lease = box.lease_until = None
            if box.state == "expired":
                box.state = box.options.pop("resume", "setup")
        box.save()
        return box


def access(box, *, persist=True):
    require_account(box.provider, box.user_id)
    try:
        response = api(
            "POST",
            CONFIG[box.provider][1],
            data=dict(
                config(box.provider),
                grant_type="refresh_token",
                refresh_token=unseal(box.credential),
            ),
        )
    except Problem as exc:
        if exc.status == 400:
            raise Problem(
                "Autorisation expirée. Reconnecte cette boîte.", 401
            ) from None
        raise
    if persist and response.get("refresh_token"):
        new = seal(response["refresh_token"])
        if not Connection.objects.filter(
            pk=box.pk, credential=box.credential, version=box.version
        ).update(credential=new):
            raise Problem("La connexion a changé. Réessaie.", 409)
        box.credential = new
    if not response.get("access_token"):
        raise Problem("Accès à renouveler.", 401)
    return response["access_token"]


def decode(data):
    try:
        return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
    except (ValueError, TypeError):
        raise Problem("Document illisible.", 422) from None


def safe_link(link):
    u = urlsplit(link)
    if (
        u.scheme != "https"
        or u.netloc != "graph.microsoft.com"
        or not u.path.startswith("/v1.0/")
    ):
        raise Problem("Lien de reprise refusé.")
    return link


def allowed(box, folder, sender):
    return bool(
        sender
        and folder in box.options["folders"]
        and sender.casefold() not in box.options["exclude"]
    )


class MailText(HTMLParser):
    """Plain text only. No rendering, resource fetches or quoted history."""

    def __init__(self):
        super().__init__()
        self.chunks = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "blockquote", "head", "noscript", "svg"):
            self.hidden += 1
        if tag in ("p", "div", "br", "tr", "li"):
            self.chunks.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "blockquote", "head", "noscript", "svg"):
            self.hidden = max(self.hidden - 1, 0)

    def handle_data(self, data):
        if not self.hidden:
            self.chunks.append(data)


def authenticated_sender(header, author, google):
    # Only the topmost receiving provider's Authentication-Results may be used.
    # Fail closed on ambiguous/missing evidence. Never infer trust from the From name.
    value = " ".join(header.casefold().split())
    if google and not value.startswith("mx.google.com;"):
        return False
    if not google and "compauth=pass" not in value:
        return False
    domain = author.rpartition("@")[2]
    return bool(
        domain
        and re.search(
            r"\bdmarc=pass\b[^;]*\bheader\.from=" + re.escape(domain) + r"(?=[;\s]|$)",
            value,
        )
    )


class Reader:
    def __init__(self, box):
        self.box = box
        self.token = access(box)
        self.gmail = box.provider == "gmail"
        self.folders = {}
        self.headers = {
            "Prefer": 'IdType="ImmutableId", outlook.body-content-type="text"'
        }

    def get(self, url, **params):
        return api(
            "GET",
            url,
            self.token,
            headers={} if self.gmail else self.headers,
            params=params,
        )

    def changes(self, cursor):
        """One page per call. Advance only when its job references are committed."""
        box = self.box
        after = box.since - timedelta(days=box.options["days"])
        if self.gmail:
            if not cursor:
                cursor = {"start": self.get(GMAIL + "/profile")["historyId"]}
            if "start" in cursor:
                page = self.get(
                    GMAIL + "/messages",
                    q=f"after:{int(after.timestamp())} ("
                    + " OR ".join("in:" + f for f in box.options["folders"])
                    + ")",
                    pageToken=cursor.get("next"),
                    maxResults=100,
                )
                new = (
                    dict(cursor, next=page["nextPageToken"])
                    if page.get("nextPageToken")
                    else {"history": cursor["start"]}
                )
                return [m["id"] for m in page.get("messages", [])], new, False
            page = self.get(
                GMAIL + "/history",
                startHistoryId=cursor["history"],
                pageToken=cursor.get("next"),
            )
            ids = {
                m["id"] for h in page.get("history", []) for m in h.get("messages", [])
            }
            more = page.get("nextPageToken")
            return (
                sorted(ids),
                (dict(cursor, next=more) if more else {"history": page["historyId"]}),
                not more,
            )
        folders = box.options["folders"]
        i = cursor.get("index", 0)
        folder = folders[i]
        fid = "sentitems" if folder == "sent" else "inbox"
        if cursor.get(folder):
            page = self.get(safe_link(unseal(cursor[folder])))
        else:
            page = self.get(
                GRAPH + "/mailFolders/" + fid + "/messages/delta",
                **{
                    "$select": "id,receivedDateTime",
                    "$filter": "receivedDateTime ge "
                    + after.strftime("%Y-%m-%dT%H:%M:%SZ"),
                },
            )
        more = page.get("@odata.nextLink")
        new = {
            **cursor,
            folder: seal(safe_link(more or page["@odata.deltaLink"])),
            "index": i if more else (i + 1) % len(folders),
        }
        return [m["id"] for m in page["value"]], new, not more and not new["index"]

    def message(self, ref, *, content=True):
        box = self.box
        if not Connection.objects.filter(
            pk=box.pk, version=box.version, state__in=["import", "review", "active"]
        ).exists():
            raise Problem("Connexion inactive.", 409)
        path = (GMAIL if self.gmail else GRAPH) + "/messages/" + quote(ref, safe="")
        files = []
        raw = ""
        subject = ""
        verified = False
        if self.gmail:
            meta = self.get(
                path,
                format="metadata",
                metadataHeaders=["From", "Date", "Authentication-Results", "Subject"],
            )
            labels = set(meta.get("labelIds", []))
            if labels & {"DRAFT", "TRASH", "SPAM"}:
                return
            folder = (
                "sent" if "SENT" in labels else "inbox" if "INBOX" in labels else ""
            )
            head = {
                h["name"].lower(): h["value"]
                for h in reversed(meta["payload"]["headers"])
            }
            author = parseaddr(head.get("from", ""))[1].casefold()
            if not allowed(box, folder, author):
                return
            sent = datetime.fromtimestamp(int(meta["internalDate"]) / 1000, tz.utc)
            try:
                dt = parsedate_to_datetime(head.get("date", ""))
                if dt.tzinfo and abs((sent - dt).total_seconds()) < 86400:
                    sent = dt
            except (TypeError, ValueError, OverflowError):
                pass
            thread = meta.get("threadId", ref)
            verified = authenticated_sender(
                head.get("authentication-results", ""), author, True
            )
            if sent < box.since - timedelta(days=box.options["days"]):
                return
            if content:
                subject = head.get("subject", "")
                body = self.get(path, format="full")
                if set(body.get("labelIds", [])) != labels:
                    raise Problem("Dossier modifié pendant la lecture.", 409)
                html = MailText()
                stack = [body["payload"]]
                while stack:
                    part = stack.pop()
                    if part.get("mimeType") == "message/rfc822":
                        continue
                    stack.extend(part.get("parts", []))
                    data = part.get("body", {})
                    if (
                        not part.get("filename")
                        and part.get("mimeType") == "text/plain"
                    ):
                        raw += (
                            decode(data.get("data", "")).decode(errors="replace") + "\n"
                        )
                    elif (
                        not part.get("filename") and part.get("mimeType") == "text/html"
                    ):
                        html.feed(decode(data.get("data", "")).decode(errors="replace"))
                    elif box.options["documents"] and part.get("filename"):
                        if len(files) >= 5 or data.get("size", 0) > 8_000_000:
                            raise Problem(
                                "Document trop volumineux ou trop de pièces jointes.",
                                413,
                            )
                        if data.get("attachmentId"):
                            data = self.get(
                                path
                                + "/attachments/"
                                + quote(data["attachmentId"], safe="")
                            )
                        files.append((part["filename"], decode(data.get("data", ""))))
                if not raw.strip():
                    raw = "".join(html.chunks)
        else:
            for f in box.options["folders"]:
                if f not in self.folders:
                    self.folders[f] = self.get(
                        GRAPH
                        + "/mailFolders/"
                        + ("sentitems" if f == "sent" else "inbox"),
                        **{"$select": "id"},
                    )["id"]
            meta = self.get(
                path,
                **{
                    "$select": "from,sentDateTime,receivedDateTime,parentFolderId,isDraft,conversationId,hasAttachments"
                },
            )
            folder = next(
                (f for f, v in self.folders.items() if meta["parentFolderId"] == v), ""
            )
            author = (
                meta.get("from", {})
                .get("emailAddress", {})
                .get("address", "")
                .casefold()
            )
            if meta.get("isDraft") or not allowed(box, folder, author):
                return
            sent = parse_datetime(meta.get("sentDateTime") or meta["receivedDateTime"])
            if not sent or sent < box.since - timedelta(days=box.options["days"]):
                return
            thread = meta.get("conversationId") or ref
            if content:
                body = self.get(
                    path,
                    **{
                        "$select": "uniqueBody,parentFolderId,internetMessageHeaders,subject"
                    },
                )
                auth = next(
                    (
                        h["value"]
                        for h in body.get("internetMessageHeaders", [])
                        if h["name"].lower() == "authentication-results"
                    ),
                    "",
                )
                verified = authenticated_sender(auth, author, False)
                if meta["parentFolderId"] != body["parentFolderId"]:
                    raise Problem("Dossier modifié pendant la lecture.", 409)
                raw = body.get("uniqueBody", {}).get("content", "")
                subject = body.get("subject", "")
                if box.options["documents"] and meta.get("hasAttachments"):
                    parts = self.get(
                        path + "/attachments", **{"$select": "id,name,size,isInline"}
                    )
                    if parts.get("@odata.nextLink"):
                        raise Problem("Trop de pièces jointes.", 413)
                    for a in parts["value"]:
                        if a.get("isInline"):
                            continue
                        if len(files) >= 5 or a["size"] > 8_000_000:
                            raise Problem(
                                "Document trop volumineux ou trop de pièces jointes.",
                                413,
                            )
                        part = self.get(
                            path + "/attachments/" + quote(a["id"], safe="")
                        )
                        if "contentBytes" in part:
                            files.append((a["name"], decode(part["contentBytes"])))
        if not sent or sent < box.since - timedelta(days=box.options["days"]):
            return
        if sum(len(v) for _, v in files) > 20_000_000:
            raise Problem("Les documents dépassent 20 Mo.", 413)
        return dict(
            sender=author,
            verified=verified,
            folder=folder,
            sent=sent,
            thread=thread,
            text=(subject + "\n" if subject else "") + raw,
            files=files,
        )


def subscribe(reader):
    box = reader.box
    now = timezone.now()
    if not os.getenv("MAIL_PUBLIC_URL", "").startswith("https://"):
        # Localhost has no public webhook. Poll the same history/delta cursors.
        return
    sub = box.subscription
    if sub.get("renew", 0) > now.timestamp():
        return
    if reader.gmail:
        topic = os.getenv("MAIL_GMAIL_TOPIC")
        if not topic:
            return
        api(
            "POST",
            GMAIL + "/watch",
            reader.token,
            json={
                "topicName": topic,
                "labelIds": [f.upper() for f in box.options["folders"]],
            },
        )
        new = {"renew": (now + timedelta(days=1)).timestamp()}
    else:
        url = os.getenv("MAIL_PUBLIC_URL", "").rstrip("/")
        if not url:
            return
        expires = (now + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        endpoint = "https://graph.microsoft.com/v1.0/subscriptions"
        state = sub.get("state") or secrets.token_urlsafe(32)
        if sub.get("id"):
            try:
                item = api(
                    "PATCH",
                    endpoint + "/" + quote(sub["id"], safe=""),
                    reader.token,
                    json={"expirationDateTime": expires},
                )
            except Problem as exc:
                if exc.status not in (404, 410):
                    raise
                item = {}
        else:
            item = {}
        if not item:
            item = api(
                "POST",
                endpoint,
                reader.token,
                headers={"Prefer": 'IdType="ImmutableId"'},
                json=dict(
                    changeType="created,updated,deleted",
                    resource="me/messages",
                    notificationUrl=url + "/events/outlook/",
                    clientState=state,
                    expirationDateTime=expires,
                ),
            )
        new = dict(
            id=item["id"], state=state, renew=(now + timedelta(days=1)).timestamp()
        )
    Connection.objects.filter(pk=box.pk, version=box.version).update(subscription=new)


def revoke(box):
    try:
        if box.provider == "gmail":
            api(
                "POST",
                "https://oauth2.googleapis.com/revoke",
                data={"token": unseal(box.credential)},
            )
        elif box.subscription.get("id"):
            api(
                "DELETE",
                "https://graph.microsoft.com/v1.0/subscriptions/"
                + quote(box.subscription["id"], safe=""),
                access(box, persist=False),
            )
    except Problem:
        return False
    # Removing a Graph webhook doesn't revoke the Microsoft account grant.
    return box.provider == "gmail"
