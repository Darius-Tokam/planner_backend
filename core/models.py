"""
Models for Planner AI backend.
"""
import uuid
from django.db import models
from django.contrib.auth.models import User
from django.db.models.signals import post_save
from django.dispatch import receiver


class UserProfile(models.Model):
    """Extended user profile with planning preferences."""

    PRODUCTIVITY_CHOICES = [
        ('morning', 'Matin'),
        ('afternoon', 'Après-midi'),
        ('evening', 'Soir'),
    ]

    AUTOMATION_CHOICES = [
        ('suggestion', 'Suggestion (tout est proposé)'),
        ('semi_auto', 'Semi-automatique (petits changements auto)'),
        ('automatic', 'Automatique (déplace, explique, annulable)'),
    ]

    LLM_CHOICES = [
        ('gemini', 'Gemini (Google)'),
        ('claude', 'Claude (Anthropic)'),
        ('deepseek', 'DeepSeek (raisonnement)'),
    ]

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='profile')
    avatar_url = models.URLField(max_length=500, blank=True, null=True)
    preferred_llm = models.CharField(
        max_length=20,
        choices=LLM_CHOICES,
        default='gemini',
        help_text="Modèle IA préféré pour le chat"
    )
    min_sleep_hours = models.PositiveIntegerField(default=7)
    post_night_shift_wake_time = models.TimeField(null=True, blank=True)
    peak_productivity_time = models.CharField(
        max_length=20,
        choices=PRODUCTIVITY_CHOICES,
        default='morning'
    )
    max_deep_work_hours_per_day = models.PositiveIntegerField(default=4)
    # Only use an anonymous buffer when explicitly requested.
    use_fixed_transport = models.BooleanField(default=False)
    start_from_home = models.BooleanField(default=False)
    return_home = models.BooleanField(default=False)
    transport_time_minutes = models.PositiveIntegerField(default=0)
    prep_time_minutes = models.PositiveIntegerField(
        default=15,
        help_text="Temps de préparation avant de partir (minutes).",
    )
    safety_margin_minutes = models.PositiveIntegerField(
        default=10,
        help_text="Marge de sécurité contre les retards (minutes).",
    )
    automation_mode = models.CharField(
        max_length=12,
        choices=AUTOMATION_CHOICES,
        default='semi_auto',
        help_text="Niveau d'automatisation des réajustements (spec §8).",
    )
    auto_apply_threshold_minutes = models.PositiveIntegerField(
        default=60,
        help_text="En semi-auto: un déplacement au-delà de ce seuil est 'important' (proposé, pas appliqué).",
    )
    onboarding_completed = models.BooleanField(default=False)
    onboarding_step = models.PositiveIntegerField(default=0)
    # Compte anonyme (mode sans inscription, modele Firebase Anonymous Auth) :
    # un User Django normal, sans email, rattache a l'appareil via device_id.
    # A la connexion (Google/Apple), le compte est CONVERTI (email attache,
    # is_anonymous=False, device_id libere) au lieu d'en creer un nouveau.
    is_anonymous = models.BooleanField(
        default=False,
        help_text="Compte sans inscription, lie a un appareil via device_id.",
    )
    device_id = models.CharField(
        max_length=64,
        unique=True,
        null=True,
        blank=True,
        help_text="Identifiant d'appareil pour la reprise d'un compte anonyme.",
    )
    energy_levels = models.JSONField(
        default=dict,
        blank=True,
        help_text="Niveaux d'énergie par créneau (ex: {'morning': 'high', 'evening': 'low'})"
    )
    notification_preferences = models.JSONField(
        default=dict,
        blank=True,
        help_text="Préférences de notifications (canaux, horaires, types activés)"
    )
    public_planning_enabled = models.BooleanField(
        default=False,
        help_text="Autorise le partage public du planning via /planning/<username>/"
    )
    # Sign in with Apple: refresh token obtenu a la connexion (echange du code
    # d'autorisation) et REVOQUE a la suppression du compte — exigence Apple
    # depuis 2022 pour toute app offrant SIWA + suppression. `apple_client_id`
    # memorise l'audience du flux (Services ID web ou bundle id natif): la
    # revocation doit utiliser le meme client que l'echange.
    apple_refresh_token = models.TextField(blank=True, default='')
    apple_client_id = models.CharField(max_length=255, blank=True, default='')
    # Apple 5.1.2(i): consentement explicite AVANT tout envoi de contenu
    # utilisateur à une IA tierce (Gemini, Claude, DeepSeek, Hugging Face).
    # Null = jamais consenti ou révoqué; la date fait foi pour l'audit.
    ai_consent_at = models.DateTimeField(null=True, blank=True)
    # Agent v2 pour tout le monde depuis le 2026-08-30 (serie decisive du
    # banc: verite 20/20 x3, decision dans docs/decision-bascule-agent-v2).
    # Le retour arriere par compte reste un UPDATE, sans deploiement, pour
    # ramener un compte sur v1 en quelques secondes si v2 derape.
    agent_v2 = models.BooleanField(default=True)
    # Une seule tete (Darius, 2026-09-17): AGIR ecrit lui-meme la reponse et
    # DIRE saute (une phase LLM de moins par tour). Sa prose passe par le
    # MEME contrat que DIRE: epuration (aucune action affirmee, les faits du
    # registre parlent) et composer. Bascule par compte, retour = UPDATE.
    voix_agir = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Profile de {self.user.username}"

    class Meta:
        verbose_name = "Profil utilisateur"
        verbose_name_plural = "Profils utilisateurs"


class PreferenceUtilisateur(models.Model):
    """Memoire durable des preferences dites ou confirmees par l'utilisateur.

    Alimente l'agent v2: capture explicite (« souviens-toi que... »),
    gestion (« oublie... », « que sais-tu de moi ? ») et proposition
    inferee via chip de confirmation. Jamais de hard delete: `actif=False`
    archive, l'historique reste auditable.
    """

    CATEGORIES = [
        ('horaire', 'Horaire'),
        ('lieu', 'Lieu'),
        ('personne', 'Personne'),
        ('habitude', 'Habitude'),
        ('autre', 'Autre'),
    ]
    SOURCES = [
        ('dite', 'Dite explicitement'),
        ('inferee', 'Inferee puis confirmee'),
    ]

    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name='preferences_memoire')
    enonce = models.CharField(
        max_length=500,
        help_text="Preference en une ou deux phrases, telle que l'agent doit l'appliquer.")
    categorie = models.CharField(
        max_length=20, choices=CATEGORIES, default='autre')
    source = models.CharField(
        max_length=10, choices=SOURCES, default='dite')
    confiance = models.FloatField(
        default=1.0,
        help_text="1.0 = dite explicitement, < 1.0 = inferee puis confirmee.")
    actif = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Preference de {self.user.username}: {self.enonce[:60]}"

    class Meta:
        verbose_name = "Préférence mémorisée"
        verbose_name_plural = "Préférences mémorisées"
        ordering = ['-updated_at']


@receiver(post_save, sender=User)
def create_user_profile(sender, instance, created, **kwargs):
    """Create a UserProfile when a User is created."""
    if created:
        UserProfile.objects.create(user=instance)


@receiver(post_save, sender=User)
def save_user_profile(sender, instance, **kwargs):
    """Save the UserProfile when the User is saved."""
    if hasattr(instance, 'profile'):
        instance.profile.save()


def document_upload_to(instance, filename):
    """Storage path for an uploaded document, with a NEUTRAL extension.

    Cloudinary blocks delivery of a public_id ending in .pdf (HTTP 401) whatever
    the resource_type, so we must never let the stored name carry a .pdf (or any
    disallowed) suffix. A random extensionless name delivers fine as raw and the
    processor decides pdf-vs-image from the file's magic bytes. The human-facing
    original filename is kept separately in `file_name`.
    """
    return f"documents/{uuid.uuid4().hex}"


def document_file_storage():
    """Storage backend for uploaded documents.

    On Cloudinary, a PDF stored under the default (image) resource_type is
    BLOCKED from delivery (HTTP 401) unless the account enables PDF delivery, so
    the processor can never download it back to extract the schedule. The raw
    resource_type has no such restriction and keeps the file extension intact
    (verified empirically against the prod cloud: image-type PDF -> 401 even
    signed, raw PDF -> 200). Images are unaffected either way; storing them as
    raw still downloads fine (they are never rendered as <img> in the UI, only
    processed server-side).

    Callable (not an instance) so migrations record a stable reference instead
    of freezing environment-specific credentials, and so dev without Cloudinary
    falls back to the project default (local filesystem) storage.
    """
    from django.conf import settings
    if getattr(settings, 'CLOUDINARY_CLOUD_NAME', '') and getattr(settings, 'CLOUDINARY_API_KEY', ''):
        from cloudinary_storage.storage import RawMediaCloudinaryStorage
        return RawMediaCloudinaryStorage()
    from django.core.files.storage import default_storage
    return default_storage


class UploadedDocument(models.Model):
    """Document uploaded by user (PDF, image)."""

    DOCUMENT_TYPE_CHOICES = [
        ('course_schedule', 'Horaire de cours'),
        ('work_schedule', 'Horaire de travail'),
        ('other', 'Autre'),
    ]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='documents')
    file = models.FileField(upload_to=document_upload_to, storage=document_file_storage)
    file_name = models.CharField(max_length=255, blank=True)
    content_hash = models.CharField(max_length=64, blank=True, db_index=True)
    document_type = models.CharField(
        max_length=20,
        choices=DOCUMENT_TYPE_CHOICES,
        default='other'
    )
    extracted_data = models.JSONField(default=dict, blank=True)
    text_preview = models.TextField(blank=True, default='')
    processed = models.BooleanField(default=False)
    processing_error = models.TextField(null=True, blank=True)
    uploaded_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.get_document_type_display()} - {self.user.username}"

    class Meta:
        verbose_name = "Document uploadé"
        verbose_name_plural = "Documents uploadés"
        ordering = ['-uploaded_at']


class RouteEstimate(models.Model):
    # Only the short-lived, non-GPS Amazon result. No raw coordinates or addresses.
    key = models.CharField(primary_key=True, max_length=80)
    user = models.ForeignKey(User,on_delete=models.CASCADE)
    value = models.JSONField()
    expires = models.DateTimeField(db_index=True)


class UserPlace(models.Model):
    """A place the user goes to (work, school, gym...) with its travel time.

    Phase 1 of the planning engine: travel_minutes is the user-declared usual
    trip duration from home. A later phase can refresh it live from a maps API
    (traffic-aware) without changing the scheduling formula that consumes it:

        heure_de_depart      = début_événement - trajet - marge_de_sécurité
        début_indisponibilité = heure_de_depart - temps_de_préparation
    """

    KIND_CHOICES = [
        ('home', 'Maison'),
        ('school', 'École'),
        ('work', 'Travail'),
        ('other', 'Autre'),
    ]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='places')
    name = models.CharField(max_length=100)
    kind = models.CharField(max_length=10, choices=KIND_CHOICES, default='other')
    address = models.CharField(max_length=300, blank=True)
    aliases = models.CharField(max_length=240, blank=True)
    travel_mode = models.CharField(max_length=12, choices=[("drive", "Voiture"), ("walk", "Marche"), ("transit", "Transport en commun")], default="drive")
    confirmed = models.BooleanField(default=False)
    travel_minutes = models.PositiveIntegerField(
        default=0,
        help_text="Durée habituelle du trajet depuis la maison (minutes).",
    )
    # Coordonnées géocodées depuis `address` (rappels basés sur la localisation,
    # Phase 0). Peuplées au mieux via Nominatim; null si géocodage indisponible.
    latitude = models.FloatField(null=True, blank=True)
    longitude = models.FloatField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    @property
    def has_coordinates(self) -> bool:
        return self.latitude is not None and self.longitude is not None

    def __str__(self):
        return f"{self.name} ({self.travel_minutes} min) - {self.user.username}"

    class Meta:
        verbose_name = "Lieu"
        verbose_name_plural = "Lieux"
        ordering = ['name']
        constraints = [
            models.UniqueConstraint(fields=['user', 'name'], name='userplace_user_name_unique'),
        ]


class VisibleRecurringBlockManager(models.Manager):
    """Default manager that hides blocks awaiting confirmation.

    Extraction can create low-confidence blocks with status='pending'. They must
    NOT appear in the planning, the iCal feed, reminders, public shares, or the
    agent context until the user confirms them. Making this the default manager
    excludes pending blocks from every existing ``RecurringBlock.objects`` query
    by construction, so no read site can accidentally leak them. Use
    ``RecurringBlock.all_objects`` to reach pending blocks (confirm/reject flow).
    """

    def get_queryset(self):
        return super().get_queryset().exclude(status=RecurringBlock.STATUS_PENDING)


class RecurringBlock(models.Model):
    """Recurring time block (course, work, sleep, etc.)."""

    STATUS_ACTIVE = 'active'
    STATUS_PENDING = 'pending'
    STATUS_CHOICES = [
        (STATUS_ACTIVE, 'Actif'),
        (STATUS_PENDING, 'À confirmer'),
    ]

    BLOCK_TYPE_CHOICES = [
        ('course', 'Cours'),
        ('work', 'Travail'),
        ('sleep', 'Sommeil'),
        ('meal', 'Repas'),
        ('sport', 'Sport'),
        ('project', 'Projet'),
        ('revision', 'Révision'),
        ('other', 'Autre'),
    ]

    FLEXIBILITY_FIXED = 'fixed'
    FLEXIBILITY_FLEXIBLE = 'flexible'
    FLEXIBILITY_CHOICES = [
        (FLEXIBILITY_FIXED, 'Fixe'),
        (FLEXIBILITY_FLEXIBLE, 'Souple'),
    ]

    DAY_CHOICES = [
        (0, 'Lundi'),
        (1, 'Mardi'),
        (2, 'Mercredi'),
        (3, 'Jeudi'),
        (4, 'Vendredi'),
        (5, 'Samedi'),
        (6, 'Dimanche'),
    ]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='recurring_blocks')
    title = models.CharField(max_length=200)
    block_type = models.CharField(max_length=20, choices=BLOCK_TYPE_CHOICES)
    day_of_week = models.PositiveIntegerField(choices=DAY_CHOICES)
    start_time = models.TimeField()
    end_time = models.TimeField()
    flexibility = models.CharField(
        max_length=10,
        choices=FLEXIBILITY_CHOICES,
        null=True,
        blank=True,
        db_index=True,
    )
    duration_minutes = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Durée cible d'un bloc souple; si null, dérivée de end-start.",
    )
    location = models.CharField(max_length=200, blank=True)
    place = models.ForeignKey(
        UserPlace,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='recurring_blocks',
        help_text="Lieu de l'activité ; son travel_minutes pilote l'heure limite de départ.",
    )
    is_night_shift = models.BooleanField(default=False)
    # Bornes de validite de la recurrence (ex: entrainements « 24 aout debut »,
    # session qui finit mi-octobre). null = pas de borne de ce cote.
    start_date = models.DateField(
        null=True, blank=True,
        help_text="Premiere date ou le bloc s'applique (null = depuis toujours).",
    )
    end_date = models.DateField(
        null=True, blank=True,
        help_text="Derniere date ou le bloc s'applique (null = sans fin).",
    )
    source_document = models.ForeignKey(
        UploadedDocument,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='recurring_blocks'
    )
    active = models.BooleanField(default=True)
    status = models.CharField(
        max_length=10,
        choices=STATUS_CHOICES,
        default=STATUS_ACTIVE,
        db_index=True,
        help_text="'pending' = extrait mais en attente de confirmation utilisateur.",
    )
    confidence = models.FloatField(
        null=True,
        blank=True,
        help_text="Confiance d'extraction 0-1 (null si créé manuellement).",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    # Default manager hides pending blocks; all_objects sees everything.
    objects = VisibleRecurringBlockManager()
    all_objects = models.Manager()

    @staticmethod
    def bounds_filter(date):
        """Q object: blocs dont la fenetre [start_date, end_date] couvre date."""
        from django.db.models import Q
        return (
            (Q(start_date__isnull=True) | Q(start_date__lte=date))
            & (Q(end_date__isnull=True) | Q(end_date__gte=date))
        )

    def active_on(self, date) -> bool:
        """Le bloc s'applique-t-il a cette date (bornes start/end incluses) ?
        Ne verifie PAS le jour de semaine, seulement la fenetre de validite."""
        if self.start_date and date < self.start_date:
            return False
        if self.end_date and date > self.end_date:
            return False
        return True

    @classmethod
    def default_flexibility_for(cls, block_type):
        return (
            cls.FLEXIBILITY_FIXED
            if block_type in {'work', 'course'}
            else cls.FLEXIBILITY_FLEXIBLE
        )

    @property
    def is_flexible(self):
        return (
            self.flexibility or self.default_flexibility_for(self.block_type)
        ) == self.FLEXIBILITY_FLEXIBLE

    def effective_duration_minutes(self):
        if self.duration_minutes is not None:
            return self.duration_minutes

        start_minutes = self.start_time.hour * 60 + self.start_time.minute
        end_minutes = self.end_time.hour * 60 + self.end_time.minute
        duration = end_minutes - start_minutes
        if duration <= 0:
            duration += 24 * 60
        return duration

    def save(self, *args, **kwargs):
        if self.flexibility is None:
            self.flexibility = self.default_flexibility_for(self.block_type)
            update_fields = kwargs.get('update_fields')
            if update_fields is not None:
                kwargs['update_fields'] = set(update_fields) | {'flexibility'}
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.title} - {self.get_day_of_week_display()} {self.start_time}"

    class Meta:
        verbose_name = "Bloc récurrent"
        verbose_name_plural = "Blocs récurrents"
        ordering = ['day_of_week', 'start_time']
        # Cascade deletes / integrity must see pending blocks too.
        base_manager_name = 'all_objects'
        indexes = [
            models.Index(
                fields=['user', 'day_of_week', 'active'],
                name='recurblock_user_day_active_idx',
            ),
        ]


class Task(models.Model):
    """Task to be scheduled."""

    TASK_TYPE_CHOICES = [
        ('deep_work', 'Travail en profondeur'),
        ('shallow', 'Tâche légère'),
        ('errand', 'Course/Admin'),
    ]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='tasks')
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    deadline = models.DateTimeField(null=True, blank=True)
    # Une date seule reste une echeance; alert_at n'est pose que si une
    # notification a une heure a ete demandee ou deduite d'une heure precise.
    alert_at = models.DateTimeField(null=True, blank=True)
    recurrence = models.ForeignKey(
        'RecurrenceSeries', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='tasks',
    )
    occurrence_date = models.DateField(null=True, blank=True)
    estimated_duration_minutes = models.PositiveIntegerField(null=True, blank=True)
    # Lieu du rendez-vous (rappels de départ basés sur la localisation, Phase 0/1):
    # une tâche "Réunion 14h à l'UQAC" porte un UserPlace -> trajet + coords.
    place = models.ForeignKey(
        UserPlace,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='tasks',
    )
    task_type = models.CharField(
        max_length=20,
        choices=TASK_TYPE_CHOICES,
        default='shallow'
    )
    priority = models.PositiveIntegerField(default=5)  # 1-10
    related_course = models.CharField(max_length=100, blank=True)
    # Architecture « 1 tache = 1 livrable observable » (Darius, 2026-09-17):
    # ce que la tache doit produire, et comment on sait qu'elle est finie.
    deliverable = models.TextField(blank=True)
    done_when = models.TextField(blank=True)
    # La tache sert un objectif. Quand un objectif a des taches liees, son
    # progres se CALCULE depuis elles (Goal.progres_effectif) au lieu du
    # curseur manuel 0-100.
    goal = models.ForeignKey(
        'Goal',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='tasks',
    )
    # Chaine de travail: cette tache n'a de sens qu'apres celle-la. SET_NULL:
    # une dependance supprimee LIBERE la tache, jamais d'orpheline bloquee.
    depends_on = models.ForeignKey(
        'self',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='dependents',
    )
    completed = models.BooleanField(default=False)
    completed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    @property
    def is_blocked(self) -> bool:
        """La dependance existe et n'est pas completee."""
        return self.depends_on_id is not None and not self.depends_on.completed

    def __str__(self):
        status = "✓" if self.completed else "○"
        return f"{status} {self.title}"

    def save(self, *args, **kwargs):
        # Clamp priority between 1 and 10
        if self.priority < 1:
            self.priority = 1
        elif self.priority > 10:
            self.priority = 10
        super().save(*args, **kwargs)

    def _ensure_task_history(self, actual_minutes=None):
        """
        Idempotently ensure a TaskHistory row exists for this completed task.

        Dedup key is (user, task_title, completed_at). Because completed_at is
        set once and preserved (never overwritten once present), this stays
        stable across repeated calls, so no duplicate history is created.
        """
        from django.utils import timezone

        completed_at = self.completed_at or timezone.now()
        already = TaskHistory.objects.filter(
            user=self.user,
            task_title=self.title,
            completed_at=completed_at,
        ).exists()
        if already:
            return

        block = self.scheduled_blocks.order_by('date', 'start_time').first()

        if actual_minutes is not None:
            actual = actual_minutes
        elif block is not None and block.actual_duration_minutes is not None:
            actual = block.actual_duration_minutes
        elif self.estimated_duration_minutes is not None:
            actual = self.estimated_duration_minutes
        else:
            actual = 0

        if block is not None:
            day_of_week = block.date.weekday()
            scheduled_start = block.start_time
        else:
            day_of_week = timezone.localtime(completed_at).weekday()
            scheduled_start = None

        TaskHistory.objects.create(
            user=self.user,
            task_title=self.title,
            task_type=self.task_type,
            estimated_duration_minutes=self.estimated_duration_minutes,
            actual_duration_minutes=actual,
            scheduled_start_time=scheduled_start,
            day_of_week=day_of_week,
            completed_at=completed_at,
        )

    def mark_completed(self, actual_minutes=None):
        """
        Single source of truth for completing a Task.

        Reconciles all four completion representations:
          - Task.completed / Task.completed_at
          - ScheduledBlock.actually_completed (+ actual_duration_minutes)
          - a TaskHistory row

        Idempotent: repeated calls do not duplicate history nor overwrite an
        existing completed_at timestamp.
        """
        from django.utils import timezone

        updated_fields = []
        if not self.completed:
            self.completed = True
            updated_fields.append('completed')
        if self.completed_at is None:
            self.completed_at = timezone.now()
            updated_fields.append('completed_at')
        if updated_fields:
            self.save(update_fields=updated_fields)

        for block in self.scheduled_blocks.all():
            changed = []
            if not block.actually_completed:
                block.actually_completed = True
                changed.append('actually_completed')
            if actual_minutes is not None and block.actual_duration_minutes is None:
                block.actual_duration_minutes = actual_minutes
                changed.append('actual_duration_minutes')
            if changed:
                block.save(update_fields=changed)

        self._ensure_task_history(actual_minutes=actual_minutes)
        return self

    class Meta:
        verbose_name = "Tâche"
        verbose_name_plural = "Tâches"
        ordering = ['-priority', 'deadline', '-created_at']
        constraints = [
            models.CheckConstraint(
                condition=models.Q(priority__gte=1) & models.Q(priority__lte=10),
                name='task_priority_between_1_and_10',
            ),
            models.UniqueConstraint(
                fields=['recurrence', 'occurrence_date'],
                name='unique_task_occurrence',
            ),
        ]


class RecurrenceSeries(models.Model):
    """Regle ouverte ou bornee qui produit des occurrences independantes."""

    KIND_CHOICES = [('task', 'Tache'), ('reminder', 'Rappel')]
    FREQUENCY_CHOICES = [
        ('daily', 'Quotidien'), ('weekly', 'Hebdomadaire'),
        ('monthly', 'Mensuel'),
    ]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='recurrence_series')
    kind = models.CharField(max_length=10, choices=KIND_CHOICES)
    title = models.CharField(max_length=200)
    start_date = models.DateField()
    end_date = models.DateField(null=True, blank=True)
    frequency = models.CharField(max_length=10, choices=FREQUENCY_CHOICES)
    interval = models.PositiveSmallIntegerField(default=1)
    weekdays = models.JSONField(default=list, blank=True)
    day_of_month = models.PositiveSmallIntegerField(null=True, blank=True)
    due_time = models.TimeField(null=True, blank=True)
    alert_time = models.TimeField(null=True, blank=True)
    generated_through = models.DateField(null=True, blank=True)
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['start_date', 'id']
        indexes = [models.Index(fields=['user', 'active'])]

    def __str__(self):
        return f'{self.title} ({self.frequency})'


class Reminder(models.Model):
    """Une alerte autonome, avec son etat de livraison propre."""

    STATUS_CHOICES = [
        ('pending', 'A venir'), ('sent', 'Envoye'),
        ('missed', 'Manque'), ('cancelled', 'Annule'),
    ]
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='reminders')
    title = models.CharField(max_length=200)
    due_at = models.DateTimeField(db_index=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='pending')
    recurrence = models.ForeignKey(
        RecurrenceSeries, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='reminders',
    )
    occurrence_date = models.DateField(null=True, blank=True)
    delivered_count = models.PositiveSmallIntegerField(default=0)
    sent_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['due_at', 'id']
        constraints = [models.UniqueConstraint(
            fields=['recurrence', 'occurrence_date'], name='unique_reminder_occurrence',
        )]

    def __str__(self):
        return f'{self.title} @ {self.due_at}'


class ScheduledBlock(models.Model):
    """Scheduled instance of a task."""

    # Null on all legacy rows. A matching title or midnight is never proof of a link.
    continuation_of = models.OneToOneField(
        'self', null=True, blank=True, related_name='continuation', on_delete=models.SET_NULL,
        editable=False,
    )
    owns_task = models.BooleanField(default=False, editable=False)
    ends_at_midnight = models.BooleanField(default=False, editable=False)

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='scheduled_blocks')
    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name='scheduled_blocks')
    source_document = models.ForeignKey(
        UploadedDocument, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='scheduled_blocks',
    )
    date = models.DateField()
    start_time = models.TimeField()
    end_time = models.TimeField()
    actually_completed = models.BooleanField(default=False)
    actual_duration_minutes = models.PositiveIntegerField(null=True, blank=True)
    locked = models.BooleanField(
        default=False,
        help_text="Sanctuaire : la replanification ne déplace jamais ce bloc.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.task.title} - {self.date} {self.start_time}"

    def mark_completed(self, actual_minutes=None):
        """
        Single source of truth for completing a ScheduledBlock.

        Sets actually_completed (+ optional actual_duration_minutes) and
        delegates to the parent Task so Task.completed / completed_at and a
        TaskHistory row stay reconciled. Idempotent.
        """
        changed = []
        if not self.actually_completed:
            self.actually_completed = True
            changed.append('actually_completed')
        if actual_minutes is not None and self.actual_duration_minutes is None:
            self.actual_duration_minutes = actual_minutes
            changed.append('actual_duration_minutes')
        if changed:
            self.save(update_fields=changed)

        self.task.mark_completed(actual_minutes=actual_minutes)
        return self

    class Meta:
        verbose_name = "Bloc planifié"
        verbose_name_plural = "Blocs planifiés"
        ordering = ['date', 'start_time']
        indexes = [
            models.Index(fields=['user', 'date'], name='schedblock_user_date_idx'),
        ]


class SchedulePlanChange(models.Model):
    """A reversible schedule adjustment (spec §8 automation modes).

    Stores the day's ScheduledBlocks BEFORE and the computed target AFTER, so a
    change can be: proposed (suggestion mode / important change in semi-auto),
    applied (automatic / small semi-auto), and undone. `before`/`after` are lists
    of {task_id, start_time, end_time, actually_completed, actual_duration_minutes}.
    """

    STATUS_CHOICES = [
        ('proposed', 'Proposé'),
        ('applied', 'Appliqué'),
        ('undone', 'Annulé'),
    ]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='plan_changes')
    token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    date = models.DateField()
    before = models.JSONField(default=list)
    after = models.JSONField(default=list)
    moved = models.JSONField(default=list, blank=True)
    unplaced = models.JSONField(default=list, blank=True)
    message = models.TextField(blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='proposed')
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"PlanChange {self.token} [{self.status}] - {self.user.username}"

    class Meta:
        verbose_name = "Changement de planning"
        verbose_name_plural = "Changements de planning"
        ordering = ['-created_at']
        indexes = [models.Index(fields=['user', 'status'])]


class RecurringBlockCompletion(models.Model):
    """Tracks completion status of recurring blocks on specific dates."""

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='recurring_completions')
    recurring_block = models.ForeignKey(
        RecurringBlock,
        on_delete=models.CASCADE,
        related_name='completions'
    )
    date = models.DateField()
    completed_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.recurring_block.title} - {self.date}"

    class Meta:
        verbose_name = "Complétion bloc récurrent"
        verbose_name_plural = "Complétions blocs récurrents"
        unique_together = ['recurring_block', 'date']
        ordering = ['-date', '-completed_at']


class RecurringBlockException(models.Model):
    """Une occurrence d'un bloc récurrent ignorée/annulée pour UNE date précise.

    Marqueur NÉGATIF par date ("cette occurrence n'a pas lieu"), miroir de
    RecurringBlockCompletion (marqueur POSITIF "fait"). Modèle séparé exprès:
    les compteurs streak/progress/analytics comptent les complétions et ne
    doivent JAMAIS être pollués par des skips.

    La `date` est la date de DÉBUT de l'occurrence, c.-à-d. la date dont le jour
    de semaine == recurring_block.day_of_week (pour un bloc de nuit, c'est le
    soir où il commence, pas le matin où il finit).
    """

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='recurring_exceptions')
    recurring_block = models.ForeignKey(
        RecurringBlock,
        on_delete=models.CASCADE,
        related_name='exceptions'
    )
    date = models.DateField()
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"SKIP {self.recurring_block.title} - {self.date}"

    class Meta:
        verbose_name = "Exception bloc récurrent"
        verbose_name_plural = "Exceptions blocs récurrents"
        unique_together = ['recurring_block', 'date']
        ordering = ['-date', '-created_at']
        indexes = [models.Index(fields=['user', 'date'])]


class RecurringBlockOverride(models.Model):
    """Horaire effectif d'une occurrence, sans modifier sa série."""

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='recurring_overrides')
    recurring_block = models.ForeignKey(
        RecurringBlock, on_delete=models.CASCADE, related_name='overrides',
    )
    date = models.DateField()
    start_time = models.TimeField()
    end_time = models.TimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=['recurring_block', 'date'], name='recurring_override_block_date_uniq',
        )]
        indexes = [models.Index(fields=['user', 'date'], name='rec_override_user_date_idx')]
        ordering = ['date', 'start_time']


class TaskHistory(models.Model):
    """Historical data for completed tasks - used for AI predictions."""

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='task_history')
    task_title = models.CharField(max_length=200)
    task_type = models.CharField(max_length=20)
    estimated_duration_minutes = models.PositiveIntegerField(null=True, blank=True)
    actual_duration_minutes = models.PositiveIntegerField()
    scheduled_start_time = models.TimeField(null=True, blank=True)
    day_of_week = models.PositiveIntegerField()  # 0-6
    completed_at = models.DateTimeField()
    energy_level = models.CharField(max_length=10, blank=True)  # high, medium, low
    was_rescheduled = models.BooleanField(default=False)
    reschedule_count = models.PositiveIntegerField(default=0)

    class Meta:
        verbose_name = "Historique tâche"
        verbose_name_plural = "Historique tâches"
        ordering = ['-completed_at']
        indexes = [
            models.Index(fields=['user', 'task_type']),
            models.Index(fields=['user', 'task_title']),
        ]

    def __str__(self):
        return f"{self.task_title} - {self.actual_duration_minutes}min"


class ChatTurn(models.Model):
    """Admission durable HTTP, avant tout document ou appel d'agent.

    Un tour interrompu n'est jamais repris automatiquement : des effets peuvent
    déjà exister même si le processus n'a pas eu le temps de sauver sa réponse.
    """
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='chat_turns')
    turn_id = models.UUIDField()
    payload_hash = models.CharField(max_length=64)
    status = models.CharField(max_length=16, default='accepted', choices=[
        ('accepted', 'Accepté'), ('running', 'En cours'),
        ('completed', 'Terminé'), ('failed', 'Échec'), ('interrupted', 'Interrompu'),
    ])
    result = models.JSONField(default=dict, blank=True)
    http_status = models.PositiveSmallIntegerField(default=200)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['user', 'turn_id'], name='unique_user_chat_turn')]


class Conversation(models.Model):
    """Une conversation du chat : un fil d'historique par utilisateur.

    Style OpenCode (sessions) : chaque conversation a son propre historique.
    « Nouvelle conversation » = nouveau fil, historique vierge.
    """

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='conversations')
    titre = models.CharField(max_length=200, default="Nouvelle conversation")
    epinglee = models.BooleanField(default=False)
    archivee = models.BooleanField(default=False)
    # Pinned at creation: an open interaction never changes runtime mid-flight.
    engine_version = models.CharField(max_length=16, default='v2')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at']

    def __str__(self):
        return f"[conv {self.pk}] {self.titre}"


class ConversationMessage(models.Model):
    """Message in the chat conversation."""

    ROLE_CHOICES = [
        ('user', 'Utilisateur'),
        ('assistant', 'Assistant'),
    ]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='messages')
    conversation = models.ForeignKey(
        Conversation, on_delete=models.CASCADE, null=True, blank=True,
        related_name='messages',
    )
    role = models.CharField(max_length=10, choices=ROLE_CHOICES)
    content = models.TextField()
    attachment = models.ForeignKey(
        UploadedDocument,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='messages'
    )
    attachments = models.ManyToManyField(
        UploadedDocument, blank=True, related_name='conversation_messages')
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        preview = self.content[:50] + "..." if len(self.content) > 50 else self.content
        return f"[{self.role}] {preview}"

    class Meta:
        verbose_name = "Message"
        verbose_name_plural = "Messages"
        ordering = ['created_at']
        indexes = [
            models.Index(fields=['user', 'created_at'], name='convmsg_user_created_idx'),
        ]


class Goal(models.Model):
    """User goal (short or long term)."""

    GOAL_TYPE_CHOICES = [
        ('short_term', 'Court terme'),
        ('long_term', 'Long terme'),
    ]

    STATUS_CHOICES = [
        ('active', 'Actif'),
        ('completed', 'Terminé'),
        ('paused', 'En pause'),
        ('cancelled', 'Annulé'),
    ]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='goals')
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    goal_type = models.CharField(max_length=20, choices=GOAL_TYPE_CHOICES, default='short_term')
    deadline = models.DateField(null=True, blank=True)
    progress = models.PositiveIntegerField(default=0)  # 0-100
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='active')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.title} ({self.get_status_display()})"

    def save(self, *args, **kwargs):
        # Clamp progress between 0 and 100
        if self.progress is None or self.progress < 0:
            self.progress = 0
        elif self.progress > 100:
            self.progress = 100
        super().save(*args, **kwargs)

    def progres_effectif(self) -> int:
        """Le progres montre partout: observable quand il peut l'etre.

        Un objectif qui a des taches liees calcule son progres depuis elles
        (taches completees / taches, regle « 1 tache = 1 livrable »); un
        objectif sans taches garde son curseur manuel 0-100. Calcule a la
        lecture: aucune valeur stockee a synchroniser, donc aucun drift.
        """
        agg = self.tasks.aggregate(
            total=models.Count('id'),
            faites=models.Count('id', filter=models.Q(completed=True)),
        )
        total = agg['total'] or 0
        if not total:
            return self.progress
        return round(100 * (agg['faites'] or 0) / total)

    class Meta:
        verbose_name = "Objectif"
        verbose_name_plural = "Objectifs"
        ordering = ['-created_at']
        constraints = [
            models.CheckConstraint(
                condition=models.Q(progress__gte=0) & models.Q(progress__lte=100),
                name='goal_progress_between_0_and_100',
            ),
        ]


class SharedSchedule(models.Model):
    """Shareable link for a user's schedule."""

    SCOPE_WEEK = 'week'
    SCOPE_TODAY = 'today'
    SCOPE_CHOICES = [(SCOPE_WEEK, 'Semaine'), (SCOPE_TODAY, 'Journée')]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='shared_schedules')
    share_token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    title = models.CharField(max_length=100, blank=True, default='Mon planning')
    # Ce que le lien montre: toute la semaine (l'horaire de session), ou la
    # journee du jour ou on OUVRE le lien (lien vivant, pas fige a la date du
    # partage). Demande de Darius du 2026-09-03.
    scope = models.CharField(max_length=10, choices=SCOPE_CHOICES, default=SCOPE_WEEK)
    is_active = models.BooleanField(default=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    include_tasks = models.BooleanField(default=False)  # Include scheduled tasks or just recurring
    created_at = models.DateTimeField(auto_now_add=True)
    view_count = models.PositiveIntegerField(default=0)

    def __str__(self):
        return f"Partage {self.share_token} - {self.user.username}"

    @property
    def share_url(self):
        return f"/shared/{self.share_token}"

    def is_valid(self):
        """Check if the share link is still valid."""
        if not self.is_active:
            return False
        if self.expires_at:
            from django.utils import timezone
            return timezone.now() < self.expires_at
        return True

    class Meta:
        verbose_name = "Planning partagé"
        verbose_name_plural = "Plannings partagés"
        ordering = ['-created_at']


class Connection(models.Model):
    """A connection (friend link) between two users.

    Planner's structural superpower: it knows the REAL free slots of several
    users, so it can propose co-presence / body-doubling / study groups on the
    actual common availability (fin de cours, retour maison). A directed request
    (from_user -> to_user) that becomes mutual once accepted.
    """

    STATUS_CHOICES = [
        ('pending', 'En attente'),
        ('accepted', 'Accepté'),
    ]

    from_user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='sent_connections')
    to_user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='received_connections')
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='pending')
    created_at = models.DateTimeField(auto_now_add=True)
    accepted_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"{self.from_user.username} -> {self.to_user.username} ({self.status})"

    class Meta:
        verbose_name = "Connexion"
        verbose_name_plural = "Connexions"
        constraints = [
            models.UniqueConstraint(fields=['from_user', 'to_user'], name='connection_unique_pair'),
        ]
        indexes = [models.Index(fields=['to_user', 'status'])]


class CalendarFeed(models.Model):
    """A stable, token-secured iCal (.ics) subscription URL for a user.

    Unlike SharedSchedule (a one-off HTML share), this is a long-lived feed the
    user pastes into Google/Apple/Outlook Calendar once; those apps re-fetch it
    on their own cadence, so Planner blocks stay synced. Rotating the token
    (regenerate) instantly revokes every existing subscription.
    """
    user = models.OneToOneField(
        User, on_delete=models.CASCADE, related_name='calendar_feed'
    )
    token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    include_tasks = models.BooleanField(
        default=True,
        help_text="Inclure les tâches planifiées et les échéances, pas seulement les blocs récurrents.",
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_accessed_at = models.DateTimeField(null=True, blank=True)
    access_count = models.PositiveIntegerField(default=0)

    def __str__(self):
        return f"CalendarFeed {self.token} - {self.user.username}"

    @property
    def feed_path(self):
        return f"/api/calendar/{self.token}.ics"

    class Meta:
        verbose_name = "Flux calendrier"
        verbose_name_plural = "Flux calendrier"


class WebhookEndpoint(models.Model):
    """A user-registered outbound webhook (n8n, Zapier, Make, custom).

    When Planner events fire (task created/completed, block completed, reminder),
    a signed JSON POST is sent to `url`. This is the generic automation bridge:
    the user wires Planner into any no-code/low-code flow without Planner needing
    a per-integration connector.
    """
    EVENT_CHOICES = [
        ('task.created', 'Tâche créée'),
        ('task.completed', 'Tâche complétée'),
        ('block.completed', 'Bloc récurrent complété'),
        ('schedule.generated', 'Horaire généré'),
        ('reminder.sent', 'Rappel envoyé'),
    ]

    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name='webhook_endpoints'
    )
    url = models.URLField(max_length=1000)
    secret = models.CharField(
        max_length=64, blank=True,
        help_text="Signe chaque payload en HMAC-SHA256 (header X-Planner-Signature).",
    )
    events = models.JSONField(
        default=list, blank=True,
        help_text="Liste d'événements souscrits; vide = tous.",
    )
    description = models.CharField(max_length=200, blank=True)
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_triggered_at = models.DateTimeField(null=True, blank=True)
    last_status = models.CharField(max_length=40, blank=True)
    failure_count = models.PositiveIntegerField(default=0)

    def __str__(self):
        return f"Webhook {self.user.username} -> {self.url[:50]}"

    def wants(self, event: str) -> bool:
        """True if this endpoint should receive `event` (empty list = all)."""
        return self.active and (not self.events or event in self.events)

    class Meta:
        verbose_name = "Webhook"
        verbose_name_plural = "Webhooks"
        ordering = ['-created_at']
        indexes = [models.Index(fields=['user', 'active'])]


class PushSubscription(models.Model):
    """A Web Push (VAPID) subscription for a user's browser/PWA/device.

    Used by the Planner PWA and by downstream apps (e.g. the tenant-management
    app) to receive push notifications. One user can have several (multi-device).
    """
    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name='push_subscriptions'
    )
    endpoint = models.URLField(max_length=1000, unique=True)
    p256dh = models.CharField(max_length=255)  # client public key
    auth = models.CharField(max_length=255)    # client auth secret
    user_agent = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['user'])]

    def __str__(self):
        return f"PushSub {self.user.username} {self.endpoint[:40]}"


class DailyBrainReport(models.Model):
    """Brief quotidien du « cerveau » proactif.

    Calculé UNE fois par utilisateur et par jour (par le worker Railway ou à la
    première lecture de /insights/daily-brief/), puis mis en cache ici. Contient
    les 1-3 choses qui méritent l'attention du jour (blocs ratés reprogrammés,
    conflits à venir, échéances proches) et sert de garde d'idempotence pour le
    push quotidien.
    """
    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name='daily_brain_reports'
    )
    date = models.DateField()
    payload = models.JSONField(default=dict)
    pushed = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [('user', 'date')]
        ordering = ['-date']
        indexes = [models.Index(fields=['user', 'date'])]

    def __str__(self):
        return f"DailyBrain {self.user.username} {self.date}"


class PushSendLog(models.Model):
    """Journal anti-doublon des pushs planifies (rappels et departs).

    Le worker de rappels tourne desormais en fenetres qui se CHEVAUCHENT
    (retro-regard de 12 min contre les fissures entre ticks: un bloc de
    10:00 pile pouvait tomber entre deux fenetres et n'etre JAMAIS notifie,
    vecu 2026-08-09). Ce journal garantit UN push par occurrence.
    """

    KIND_CHOICES = [
        ('block_soon', 'Bloc bientot'),
        ('block_prep', 'Bloc preparation'),
        ('block_leave', 'Bloc depart'),
        ('task_prep', 'Tache preparation'),
        ('task_leave', 'Tache depart'),
        ('task_alert', 'Alerte de tache'),
    ]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='push_send_logs')
    kind = models.CharField(max_length=24, choices=KIND_CHOICES)
    ref = models.CharField(max_length=40)
    date = models.DateField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('user', 'kind', 'ref', 'date')
        indexes = [models.Index(fields=['user', 'date'])]

    def __str__(self):
        return f'{self.user_id}:{self.kind}:{self.ref}@{self.date}'


class McpOAuthCode(models.Model):
    """Code d'autorisation OAuth éphémère pour la connexion MCP « comme Gridar »
    (Claude ouvre planneria.app/mcp-authorize, l'utilisateur clique Autoriser,
    l'app crée ce code; le serveur MCP l'échange contre le token DRF via le
    secret partagé). Un code = un usage, 5 minutes de vie, PKCE obligatoire.
    """
    code = models.CharField(max_length=64, unique=True)
    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name='mcp_oauth_codes'
    )
    client_id = models.CharField(max_length=255)
    redirect_uri = models.TextField()
    redirect_uri_explicit = models.BooleanField(default=True)
    code_challenge = models.CharField(max_length=128)
    scopes = models.JSONField(default=list)
    resource = models.TextField(null=True, blank=True)
    expires_at = models.DateTimeField()
    used = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=['code'])]

    def __str__(self):
        return f"McpOAuthCode {self.user.username} ({'used' if self.used else 'live'})"


class AppareilPush(models.Model):
    """Appareil iOS natif enregistre pour le reveil silencieux (APNs).

    Distinct de PushSubscription (Web Push VAPID, PWA): ici le serveur ne
    montre rien a l'utilisateur, il reveille l'app en arriere-plan pour
    qu'elle relise le planning et pose ses alarmes locales. Un token = un
    appareil; un token qui change de compte suit le compte. L'environnement
    part en production et bascule en sandbox si Apple repond BadDeviceToken
    (build Xcode), voir services/apns.py.
    """

    ENVIRONNEMENT_CHOICES = [
        ('production', 'Production'),
        ('sandbox', 'Sandbox'),
    ]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='appareils_push')
    token = models.CharField(max_length=200, unique=True)
    plateforme = models.CharField(max_length=10, default='ios')
    environnement = models.CharField(
        max_length=12, choices=ENVIRONNEMENT_CHOICES, default='production'
    )
    app_version = models.CharField(max_length=20, blank=True)
    user_agent = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(auto_now=True)
    derniere_erreur = models.CharField(max_length=200, blank=True)
    notifications_autorisees = models.BooleanField(default=False)

    class Meta:
        ordering = ['-last_seen_at']

    def __str__(self):
        return f"AppareilPush {self.user.username} {self.plateforme} {self.token[:8]}"


class ReveilPlanning(models.Model):
    """Lissage des reveils APNs par utilisateur.

    demande_a > envoye_a signifie qu'un reveil est du: le Timer du processus
    ou le filet de send_reminders l'envoie et pose envoye_a.
    """

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='reveil_planning')
    demande_a = models.DateTimeField(null=True, blank=True)
    envoye_a = models.DateTimeField(null=True, blank=True)
    # Accuse de reception du telephone (bilan de pose recu) et nombre de
    # relances depuis la derniere demande: un push accepte par Apple peut ne
    # jamais atteindre l'app (budget iOS), le filet relance jusqu'a confirmation.
    confirme_a = models.DateTimeField(null=True, blank=True)
    relances = models.PositiveSmallIntegerField(default=0)

    def __str__(self):
        return f"ReveilPlanning {self.user_id} demande={self.demande_a} envoye={self.envoye_a}"


class BudgetJetonsJournalier(models.Model):
    """Quota mesuré et garde de coût par utilisateur et par jour.

    `jetons_mesures` reçoit uniquement l'usage confirmé par le fournisseur.
    `jetons` conserve le coût estimé des appels sans mesure et le coût réel
    des appels mesurés. Les deux limites sont indépendantes.
    """
    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name='budgets_jetons'
    )
    jour = models.DateField()
    jetons = models.PositiveIntegerField(default=0)
    # Usage confirme par le fournisseur. `jetons` reste le garde de cout
    # conservateur, qui inclut les appels dont l'usage est inconnu.
    jetons_mesures = models.PositiveIntegerField(default=0)
    appels_non_mesures = models.PositiveIntegerField(default=0)
    mesure_partielle = models.BooleanField(default=False)
    jetons_reserves = models.PositiveIntegerField(default=0)
    mis_a_jour = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [('user', 'jour')]
        indexes = [models.Index(fields=['user', 'jour'])]

    def __str__(self):
        return f"BudgetJetons {self.user.username} {self.jour}: {self.jetons}"


class ReservationBudgetJetons(models.Model):
    """Enveloppe admise avant les appels payants d'un tour."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    budget = models.ForeignKey(
        BudgetJetonsJournalier, on_delete=models.CASCADE, related_name='reservations',
    )
    jetons_reserves = models.PositiveIntegerField(default=0)
    jetons_factures = models.PositiveIntegerField(default=0)
    cloturee = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

# Registered here so Django discovers the durable runtime models.
from .runtime_models import (AgentRun, AgentInvocation, AgentOperation, AgentInteraction, AgentEvent, AgentModelAttempt, AgentDelivery, AgentWorkflowPurge)  # noqa: E402,F401
