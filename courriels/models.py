"""Mailbox metadata. Bodies and attachments are never job arguments."""

import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone

OWNER = settings.AUTH_USER_MODEL


class LinkRequest(models.Model):
    state_hash = models.CharField(primary_key=True, max_length=64)
    user = models.ForeignKey(OWNER, on_delete=models.CASCADE)
    provider = models.CharField(max_length=10)
    verifier = models.TextField()
    expires = models.DateTimeField()
    target = models.UUIDField(null=True)


class Connection(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(OWNER, on_delete=models.CASCADE)
    provider = models.CharField(max_length=10)
    identity = models.CharField(max_length=300)
    address = models.EmailField()
    credential = models.TextField()
    state = models.CharField(max_length=24, default="setup")
    options = models.JSONField(default=dict)
    version = models.PositiveIntegerField(default=1)
    since = models.DateTimeField(default=timezone.now)
    cursor = models.JSONField(default=dict)
    subscription = models.JSONField(default=dict)
    synced = models.DateTimeField(null=True)
    analyzed = models.DateTimeField(null=True)
    due = models.DateTimeField(default=timezone.now, db_index=True)
    error = models.CharField(max_length=160, blank=True)
    consent_at = models.DateTimeField(null=True)
    lease = models.UUIDField(null=True)
    lease_until = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "provider", "identity"], name="mail_owner_account"
            )
        ]


class Work(models.Model):
    box = models.ForeignKey(Connection, on_delete=models.CASCADE, related_name="jobs")
    ref = models.CharField(max_length=600)
    version = models.PositiveIntegerField()
    historical = models.BooleanField(default=False)
    state = models.CharField(max_length=15, default="queued", db_index=True)
    attempts = models.PositiveIntegerField(default=0)
    due = models.DateTimeField(default=timezone.now)
    fingerprint = models.CharField(max_length=64, blank=True)
    problem = models.CharField(max_length=180, blank=True)
    thread = models.CharField(max_length=600, blank=True)
    sent_at = models.DateTimeField(null=True)
    sender = models.EmailField(blank=True)
    folder = models.CharField(max_length=100, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["box", "ref", "version"], name="mail_unique_message"
            )
        ]


class Proposal(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    box = models.ForeignKey(
        Connection, on_delete=models.CASCADE, related_name="proposals"
    )
    job = models.ForeignKey(Work, on_delete=models.CASCADE, related_name="proposals")
    original = models.JSONField()
    facts = models.JSONField()
    proof = models.TextField(blank=True)
    note = models.CharField(max_length=280, blank=True)
    signature = models.CharField(max_length=64, db_index=True)
    state = models.CharField(max_length=16, default="pending", db_index=True)
    revision = models.PositiveIntegerField(default=1)
    snapshot = models.JSONField(default=dict)
    receipt = models.JSONField(default=dict)
    wake = models.DateTimeField(null=True)
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)
    notified = models.DateTimeField(null=True)


class Rule(models.Model):
    box = models.ForeignKey(Connection, on_delete=models.CASCADE, related_name="rules")
    sender = models.EmailField()
    kind = models.CharField(max_length=16)
    effect = models.CharField(max_length=16)
    label = models.CharField(max_length=120, blank=True)
    expires = models.DateField(null=True)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["box", "sender", "kind", "effect"], name="mail_personal_rule"
            )
        ]


class Usage(models.Model):
    user = models.ForeignKey(OWNER, on_delete=models.CASCADE)
    date = models.DateField()
    bucket = models.CharField(max_length=12)
    measured = models.PositiveIntegerField(default=0)
    reserved = models.PositiveIntegerField(default=0)
    unknown = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "date", "bucket"], name="mail_daily_budget"
            )
        ]


class Receipt(models.Model):
    """Human operations remain idempotent across devices and after unlinking."""

    user = models.ForeignKey(OWNER, on_delete=models.CASCADE)
    key = models.UUIDField()
    digest = models.CharField(max_length=64)
    result = models.JSONField()
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "key"], name="mail_once")
        ]


class Dispatch(models.Model):
    box = models.ForeignKey(Connection, on_delete=models.CASCADE)
    key = models.CharField(max_length=140)
    due = models.DateTimeField(db_index=True)
    state = models.CharField(max_length=16, default="pending")
    proposal = models.ForeignKey(Proposal, null=True, on_delete=models.CASCADE)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["box", "key"], name="mail_notice_once")
        ]
