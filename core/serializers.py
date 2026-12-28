"""
Serializers for Planner AI backend.
"""
from datetime import timedelta
from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.db.models import Count, Q
from django.utils import timezone
from rest_framework import serializers

from .models import (
    UserProfile,
    UserPlace,
    UploadedDocument,
    RecurringBlock,
    RecurringBlockCompletion,
    RecurringBlockException,
    Task,
    Reminder,
    RecurrenceSeries,
    ScheduledBlock,
    ConversationMessage,
    SharedSchedule,
    Goal,
)


class UserProfileSerializer(serializers.ModelSerializer):
    """Serializer for UserProfile model.

    B23: exposes the ``energy_levels`` and ``notification_preferences``
    JSONFields (added by T1) as read/write fields so the frontend
    ``PATCH /profile/`` actually persists them. They are declared explicitly
    (rather than relying on ``Meta.fields`` auto-mapping) and dropped in
    ``get_fields`` when the underlying model does not yet carry them, so the
    serializer stays usable against an older schema without raising.
    """

    energy_levels = serializers.JSONField(required=False)
    notification_preferences = serializers.JSONField(required=False)

    class Meta:
        model = UserProfile
        fields = [
            'avatar_url',
            'preferred_llm',
            'min_sleep_hours',
            'post_night_shift_wake_time',
            'peak_productivity_time',
            'max_deep_work_hours_per_day',
            'use_fixed_transport', 'start_from_home', 'return_home',
            'transport_time_minutes',
            'prep_time_minutes',
            'safety_margin_minutes',
            'automation_mode',
            'auto_apply_threshold_minutes',
            'energy_levels',
            'notification_preferences',
            'onboarding_completed',
            'onboarding_step',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['created_at', 'updated_at']

    def get_fields(self):
        fields = super().get_fields()
        model_field_names = {f.name for f in UserProfile._meta.get_fields()}
        for name in ('energy_levels', 'notification_preferences'):
            if name not in model_field_names:
                fields.pop(name, None)
        return fields


class UserSerializer(serializers.ModelSerializer):
    """Serializer for User model with profile."""

    profile = UserProfileSerializer(read_only=True)
    # Compte anonyme (sans inscription) : expose en top-level pour que le
    # client sache quand proposer la creation de compte. Lecture seule,
    # defensive si le profil manque (donnees anciennes).
    is_anonymous = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = ['id', 'username', 'email', 'first_name', 'last_name',
                  'date_joined', 'profile', 'is_anonymous']
        read_only_fields = ['id', 'date_joined', 'is_anonymous']

    def get_is_anonymous(self, obj):
        from core.anonyme import est_anonyme
        return est_anonyme(obj)


class UserRegistrationSerializer(serializers.ModelSerializer):
    """Serializer for user registration."""

    password = serializers.CharField(write_only=True, validators=[validate_password])
    password_confirm = serializers.CharField(write_only=True)

    class Meta:
        model = User
        fields = ['username', 'email', 'password', 'password_confirm', 'first_name', 'last_name']

    def validate_email(self, value):
        # Django's User has no unique email; enforce it here so a second account
        # can't be created on the same address (root cause of the Google-login
        # 409 "plusieurs comptes partagent cet email"). Case-insensitive.
        if value and User.objects.filter(email__iexact=value).exists():
            raise serializers.ValidationError(
                "Un compte existe déjà avec cet email. Connectez-vous."
            )
        return value

    def validate(self, attrs):
        if attrs['password'] != attrs['password_confirm']:
            raise serializers.ValidationError({
                'password_confirm': "Les mots de passe ne correspondent pas."
            })
        return attrs

    def create(self, validated_data):
        validated_data.pop('password_confirm')
        user = User.objects.create_user(**validated_data)
        return user


class UploadedDocumentSerializer(serializers.ModelSerializer):
    """Serializer for UploadedDocument model."""

    # Client-facing aliases for document_type. The /chat/ upload path is lenient
    # (it stores the raw value and the processor normalizes it afterwards), so a
    # client sending document_type="schedule" works there but used to 400 here.
    # Normalizing before ChoiceField validation gives the /documents/ upload path
    # the same contract. Unknown values still fail validation as before.
    _DOC_TYPE_ALIASES = {
        'schedule': 'course_schedule',
        'course': 'course_schedule',
        'cours': 'course_schedule',
        'course_schedule': 'course_schedule',
        'horaire': 'course_schedule',
        'work': 'work_schedule',
        'travail': 'work_schedule',
        'work_schedule': 'work_schedule',
        'other': 'other',
        'autre': 'other',
    }

    def to_internal_value(self, data):
        # Multipart payloads arrive as an immutable QueryDict; copy before edit.
        if hasattr(data, 'copy'):
            data = data.copy()
        raw = data.get('document_type')
        if raw:
            data['document_type'] = self._DOC_TYPE_ALIASES.get(
                str(raw).strip().lower(), raw
            )
        return super().to_internal_value(data)

    class Meta:
        model = UploadedDocument
        fields = [
            'id',
            'file',
            'document_type',
            'extracted_data',
            'processed',
            'processing_error',
            'uploaded_at',
        ]
        read_only_fields = ['id', 'extracted_data', 'processed', 'processing_error', 'uploaded_at']


class UserPlaceSerializer(serializers.ModelSerializer):
    """Serializer for UserPlace (travel-time engine + geo coordinates)."""

    class Meta:
        model = UserPlace
        fields = ['id', 'name', 'kind', 'address', 'travel_minutes', 'confirmed', 'aliases', 'travel_mode',
                  'latitude', 'longitude', 'created_at']
        # lat/lng are populated server-side by geocoding, never client-supplied.
        read_only_fields = ['id', 'confirmed', 'latitude', 'longitude', 'created_at']


class RecurringBlockSerializer(serializers.ModelSerializer):
    """Serializer for RecurringBlock model."""

    day_of_week_display = serializers.CharField(source='get_day_of_week_display', read_only=True)
    block_type_display = serializers.CharField(source='get_block_type_display', read_only=True)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Scope `place` choices to the requesting user's own places (no IDOR).
        request = self.context.get('request')
        if request is not None and 'place' in self.fields:
            user = getattr(request, 'user', None)
            if user is not None and user.is_authenticated:
                self.fields['place'].queryset = UserPlace.objects.filter(user=user)

    class Meta:
        model = RecurringBlock
        fields = [
            'id',
            'title',
            'block_type',
            'block_type_display',
            'day_of_week',
            'day_of_week_display',
            'start_time',
            'end_time',
            'flexibility',
            'location',
            'place',
            'is_night_shift',
            'start_date',
            'end_date',
            'source_document',
            'active',
            'status',
            'confidence',
            'created_at',
        ]
        read_only_fields = [
            'id', 'created_at', 'day_of_week_display', 'block_type_display',
            'status', 'confidence',
        ]

    def validate(self, attrs):
        start_time = attrs.get('start_time') or (
            self.instance.start_time if self.instance is not None else None
        )
        end_time = attrs.get('end_time') or (
            self.instance.end_time if self.instance is not None else None
        )
        is_night_shift = attrs.get('is_night_shift')
        if is_night_shift is None and self.instance is not None:
            is_night_shift = self.instance.is_night_shift
        block_type = attrs.get('block_type') or (
            self.instance.block_type if self.instance is not None else None
        )
        day_of_week = attrs.get('day_of_week')
        if day_of_week is None and self.instance is not None:
            day_of_week = self.instance.day_of_week

        if start_time and end_time:
            if start_time == end_time:
                raise serializers.ValidationError({
                    'end_time': "La durée doit être non nulle (fin différente du début)."
                })
            if not is_night_shift and start_time > end_time:
                # Bloc overnight (ex sommeil 23:00-07:00, quart de nuit): on
                # AUTO-DÉTECTE le night shift au lieu de rejeter, comme le fait
                # l'outil create_block de l'agent. Sinon le front / l'API REST ne
                # peut pas créer un sommeil ou un quart de nuit sans cocher
                # explicitement la case is_night_shift.
                attrs['is_night_shift'] = True
                is_night_shift = True

        request = self.context.get('request')
        user = getattr(request, 'user', None) if request is not None else None

        # Ne contrôle le chevauchement QUE si un champ pertinent pour l'horaire
        # change (ou à la création). Un PATCH de métadonnées seules (title, active,
        # location, place) ne doit JAMAIS être bloqué par un chevauchement
        # préexistant: des blocs qui se chevauchent existent en base (l'extraction
        # de documents et les outils agent créent via l'ORM, hors ce serializer),
        # et l'utilisateur doit pouvoir les renommer/désactiver pour les résoudre.
        target_active = attrs.get('active')
        if target_active is None:
            target_active = self.instance.active if self.instance is not None else True

        active_changed_to_true = (
            self.instance is not None
            and attrs.get('active') is True
            and not self.instance.active
        )
        scheduling_fields = {'place','start_time', 'end_time', 'day_of_week', 'block_type', 'is_night_shift'}
        is_create = self.instance is None
        scheduling_changed = (
            is_create
            or active_changed_to_true
            or bool(scheduling_fields & set(attrs))
        )

        if (
            user is not None
            and user.is_authenticated
            and target_active
            and scheduling_changed
            and start_time
            and end_time
            and day_of_week is not None
            and block_type
        ):
            from services.scheduling.overlap import find_recurring_conflicts

            # Flexibilité RÉSOLUE: si le type change (ou création), suit le défaut
            # du NOUVEAU type; sinon respecte l'instance (override éventuel). Évite
            # le trou (sport->work chevauchant qui passait) et la sur-restriction
            # (work->sport chevauchant qui était refusé alors que le souple cède).
            if is_create or 'block_type' in attrs:
                is_flexible = (
                    RecurringBlock.default_flexibility_for(block_type)
                    == RecurringBlock.FLEXIBILITY_FLEXIBLE
                )
            else:
                is_flexible = self.instance.is_flexible
            conflicts = find_recurring_conflicts(
                user,
                day_of_week,
                start_time,
                end_time,
                bool(is_night_shift),
                exclude_id=getattr(self.instance, 'id', None),
                proposed_place=attrs.get("place"), new_is_flexible=is_flexible,
                start_date=attrs.get('start_date', getattr(self.instance, 'start_date', None)),
                end_date=attrs.get('end_date', getattr(self.instance, 'end_date', None)),
            )
            if conflicts:
                overlap = conflicts[0]
                from services.scheduling.constraints import describe_data
                raise serializers.ValidationError({
                    'non_field_errors': [
                        'Chevauchement : ' + '; '.join(describe_data(c) for c in overlap.planning_conflicts)
                    ]
                })
        return attrs


class RecurringBlockCompletionSerializer(serializers.ModelSerializer):
    """Serializer for RecurringBlockCompletion model."""

    class Meta:
        model = RecurringBlockCompletion
        fields = ['id', 'recurring_block', 'date', 'completed_at']
        read_only_fields = ['id', 'completed_at']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # S7: scope the recurring_block choices to blocks owned by the
        # requesting user so a user cannot create a completion that
        # references another user's block (IDOR).
        request = self.context.get('request')
        if request is not None and 'recurring_block' in self.fields:
            user = getattr(request, 'user', None)
            if user is not None and user.is_authenticated:
                self.fields['recurring_block'].queryset = (
                    RecurringBlock.objects.filter(user=user)
                )

    def validate_recurring_block(self, value):
        # Defense in depth: even if the field queryset was not scoped
        # (e.g. serializer used without request context), reject blocks
        # that belong to another user.
        request = self.context.get('request')
        if request is not None:
            user = getattr(request, 'user', None)
            if user is not None and user.is_authenticated and value.user_id != user.id:
                raise serializers.ValidationError(
                    "Ce bloc récurrent ne vous appartient pas."
                )
        return value


class RecurringBlockExceptionSerializer(serializers.ModelSerializer):
    """Serializer for RecurringBlockException (a skipped/cancelled occurrence)."""

    class Meta:
        model = RecurringBlockException
        fields = ['id', 'recurring_block', 'date', 'created_at']
        read_only_fields = ['id', 'created_at']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # S7: scope recurring_block choices to the requesting user's blocks (IDOR).
        request = self.context.get('request')
        if request is not None and 'recurring_block' in self.fields:
            user = getattr(request, 'user', None)
            if user is not None and user.is_authenticated:
                self.fields['recurring_block'].queryset = (
                    RecurringBlock.objects.filter(user=user)
                )

    def validate_recurring_block(self, value):
        request = self.context.get('request')
        if request is not None:
            user = getattr(request, 'user', None)
            if user is not None and user.is_authenticated and value.user_id != user.id:
                raise serializers.ValidationError(
                    "Ce bloc récurrent ne vous appartient pas."
                )
        return value


class MailOrigin(serializers.Field):
    """One lookup per authenticated serializer context. Never expose raw mail."""
    def __init__(self):
        super().__init__(source='*', read_only=True)

    def to_representation(self, obj):
        from courriels.models import Proposal
        from rest_framework_simplejwt.authentication import JWTAuthentication
        request = self.context.get('request')
        if request is None or obj.user_id != getattr(getattr(request, 'user', None), 'pk', None):
            return None
        if getattr(request, 'successful_authenticator', None) is not None and not isinstance(
                request.successful_authenticator, JWTAuthentication):
            return None
        key = ('mail_origins', obj.user_id)
        if key not in self.context:
            rows = Proposal.objects.filter(box__user_id=obj.user_id, state='applied').order_by('updated')
            self.context[key] = {(kind, pk): str(ref) for ref, kind, pk in rows.values_list(
                'pk', 'receipt__after__kind', 'receipt__after__id')}
        kind = {Task:'task', ScheduledBlock:'event', Reminder:'reminder'}[type(obj)]
        return self.context[key].get((kind, obj.pk))


class TaskSerializer(serializers.ModelSerializer):
    """Serializer for Task model."""

    mail_origin = MailOrigin()
    task_type_display = serializers.CharField(source='get_task_type_display', read_only=True)
    # Nested read-only venue so the frontend can show distance / departure for a
    # located task (ex: "Réunion 14h à l'UQAC"). `place` (write) sets the FK.
    place_detail = UserPlaceSerializer(source='place', read_only=True)
    # La dependance n'est pas completee: la tache attend son tour.
    is_blocked = serializers.BooleanField(read_only=True)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Scope `place` choices to the requesting user's own places (no IDOR).
        # Meme cloture pour `goal` et `depends_on`: un id d'un autre compte
        # doit etre invisible, pas seulement refuse.
        request = self.context.get('request')
        if request is not None:
            user = getattr(request, 'user', None)
            if user is not None and user.is_authenticated:
                if 'place' in self.fields:
                    self.fields['place'].queryset = UserPlace.objects.filter(user=user)
                if 'goal' in self.fields:
                    self.fields['goal'].queryset = Goal.objects.filter(user=user)
                if 'depends_on' in self.fields:
                    self.fields['depends_on'].queryset = Task.objects.filter(user=user)

    class Meta:
        model = Task
        fields = [
            'mail_origin',
            'id',
            'title',
            'description',
            'deliverable',
            'done_when',
            'goal',
            'depends_on',
            'is_blocked',
            'deadline',
            'alert_at',
            'recurrence',
            'occurrence_date',
            'estimated_duration_minutes',
            'task_type',
            'task_type_display',
            'priority',
            'related_course',
            'place',
            'place_detail',
            'completed',
            'completed_at',
            'created_at',
        ]
        read_only_fields = ['id', 'completed_at', 'created_at', 'task_type_display',
                            'place_detail', 'is_blocked', 'recurrence', 'occurrence_date']

    def validate(self, attrs):
        deadline = attrs.get('deadline', getattr(self.instance, 'deadline', None))
        alert = attrs.get('alert_at', getattr(self.instance, 'alert_at', None))
        if alert and not deadline:
            raise serializers.ValidationError({'alert_at': "Une alerte exige une échéance."})
        if alert and deadline and alert > deadline:
            raise serializers.ValidationError({'alert_at': "L'alerte suit l'échéance."})
        return attrs

    def validate_priority(self, value):
        if value < 1 or value > 10:
            raise serializers.ValidationError("La priorité doit être entre 1 et 10.")
        return value

    def validate_place(self, value):
        # Defense in depth against IDOR even without request-scoped queryset.
        request = self.context.get('request')
        if value is not None and request is not None:
            user = getattr(request, 'user', None)
            if user is not None and user.is_authenticated and value.user_id != user.id:
                raise serializers.ValidationError("Ce lieu ne vous appartient pas.")
        return value

    def _proprietaire(self):
        request = self.context.get('request')
        user = getattr(request, 'user', None) if request is not None else None
        return user if user is not None and user.is_authenticated else None

    def validate_goal(self, value):
        user = self._proprietaire()
        if value is not None and user is not None and value.user_id != user.id:
            raise serializers.ValidationError("Cet objectif ne vous appartient pas.")
        return value

    def validate_depends_on(self, value):
        if value is None:
            return value
        user = self._proprietaire()
        if user is not None and value.user_id != user.id:
            raise serializers.ValidationError("Cette tâche ne vous appartient pas.")
        if self.instance is not None and value.pk == self.instance.pk:
            raise serializers.ValidationError(
                "Une tâche ne peut pas dépendre d'elle-même.")
        # Pas de cycle: on remonte la chaine depuis la dependance proposee;
        # retomber sur la tache editee fermerait une boucle ou plus personne
        # ne se debloque. Borne dure: une chaine legitime n'approche jamais
        # 100 maillons, et la borne protege d'une boucle deja en base.
        if self.instance is not None:
            courant, pas = value, 0
            while courant is not None and pas < 100:
                if courant.pk == self.instance.pk:
                    raise serializers.ValidationError(
                        "Cette dépendance créerait un cycle.")
                courant = courant.depends_on
                pas += 1
        return value


class ReminderSerializer(serializers.ModelSerializer):
    mail_origin = MailOrigin()

    class Meta:
        model = Reminder
        fields = ['id', 'mail_origin', 'title', 'due_at', 'status', 'recurrence',
                  'occurrence_date', 'delivered_count', 'sent_at', 'created_at']
        read_only_fields = ['id', 'status', 'recurrence', 'occurrence_date',
                            'delivered_count', 'sent_at', 'created_at']

    def validate_due_at(self, value):
        if value <= timezone.now():
            raise serializers.ValidationError('Choisis une heure future.')
        return value

    def validate(self, attrs):
        due_at = attrs.get('due_at', getattr(self.instance, 'due_at', None))
        if due_at and due_at <= timezone.now():
            raise serializers.ValidationError({'due_at': 'Choisis une heure future.'})
        return attrs


class RecurrenceSeriesSerializer(serializers.ModelSerializer):
    class Meta:
        model = RecurrenceSeries
        fields = ['id', 'kind', 'title', 'start_date', 'end_date', 'frequency',
                  'interval', 'weekdays', 'day_of_month', 'due_time',
                  'alert_time', 'active', 'created_at']
        read_only_fields = ['id', 'active', 'created_at']

    def validate(self, attrs):
        from services.reminder_series import validate_series
        current = self.instance
        if current is not None and ('kind' in attrs and attrs['kind'] != current.kind
                                    or 'start_date' in attrs and attrs['start_date'] != current.start_date):
            raise serializers.ValidationError("Le type et la date de début d'une série ne changent pas.")
        def field(name, fallback=None):
            return attrs.get(name, getattr(current, name, fallback))
        start = field('start_date')
        if start < timezone.localdate() - timedelta(days=365):
            raise serializers.ValidationError({'start_date': 'Début trop ancien.'})
        try:
            validate_series(
                kind=field('kind'), start_date=start,
                end_date=field('end_date'), frequency=field('frequency'),
                interval=field('interval', 1), weekdays=field('weekdays', []),
                day_of_month=field('day_of_month'), due_time=field('due_time'),
                alert_time=field('alert_time'),
            )
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from exc
        return attrs


class TaskCompleteSerializer(serializers.Serializer):
    """Serializer for completing a task."""

    actual_duration_minutes = serializers.IntegerField(required=False, min_value=1)


class GoalSerializer(serializers.ModelSerializer):
    """Serializer for Goal model.

    Les objectifs existaient en base et alimentaient l'agent (contexte du jour,
    cerveau quotidien) mais n'avaient AUCUNE route REST: la page Objectifs
    tenait tout dans un store local. Un objectif créé par l'agent ou par le MCP
    restait donc invisible dans l'interface, et un objectif créé dans
    l'interface était invisible pour l'agent. Cette classe branche les deux
    bouts sur la même table.

    `type` plutôt que `goal_type`: c'est le nom qu'utilise déjà le contrat
    TypeScript côté front. `source` fait le pont vers le champ du modèle.
    """

    # `required=False` sans `default`: un `default` rend le champ absent
    # ÉQUIVALENT à « short_term », donc un PUT qui omet `type` remettrait
    # silencieusement un objectif long terme en court terme, alors qu'il laisse
    # les autres champs omis tranquilles. Sans default, un champ absent
    # n'atteint pas validated_data: à la création le modèle applique le sien, à
    # la mise à jour la valeur existante est conservée.
    type = serializers.ChoiceField(
        source='goal_type',
        choices=Goal.GOAL_TYPE_CHOICES,
        required=False,
    )

    class Meta:
        model = Goal
        fields = [
            'id',
            'title',
            'description',
            'type',
            'deadline',
            'progress',
            'status',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']

    def validate_progress(self, value):
        # Le modèle clamp déjà dans save(), mais une CheckConstraint en base
        # rendrait un 500 là où l'API doit répondre 400.
        if value < 0 or value > 100:
            raise serializers.ValidationError("La progression doit être entre 0 et 100.")
        return value

    def to_representation(self, instance):
        # Un objectif qui a des taches liees montre le progres OBSERVABLE
        # (taches completees / taches, regle « 1 tache = 1 livrable »); le
        # curseur manuel reste la valeur des objectifs sans taches. Les
        # comptes accompagnent pour que l'interface puisse dire « 4/9 ».
        data = super().to_representation(instance)
        agg = instance.tasks.aggregate(
            total=Count('id'),
            faites=Count('id', filter=Q(completed=True)),
        )
        total, faites = agg['total'] or 0, agg['faites'] or 0
        data['tasks_total'] = total
        data['tasks_done'] = faites
        if total:
            data['progress'] = round(100 * faites / total)
        return data

    def validate(self, attrs):
        # 100% et « actif » sont contradictoires. L'agent applique déjà cette
        # règle dans update_goal; l'API la tient aussi pour que les deux
        # chemins d'écriture produisent le même état.
        progress = attrs.get('progress', getattr(self.instance, 'progress', 0))
        status_value = attrs.get('status', getattr(self.instance, 'status', 'active'))
        if progress >= 100 and status_value == 'active':
            attrs['status'] = 'completed'
        return attrs


class ScheduledBlockSerializer(serializers.ModelSerializer):
    """Serializer for ScheduledBlock model."""

    mail_origin = MailOrigin()
    task_title = serializers.CharField(source='task.title', read_only=True)
    task = TaskSerializer(read_only=True)

    class Meta:
        model = ScheduledBlock
        fields = [
            'mail_origin',
            'id',
            'task',
            'task_title',
            'date',
            'start_time',
            'end_time',
            'actually_completed',
            'actual_duration_minutes',
            'locked',
            'created_at',
        ]
        read_only_fields = ['id', 'task', 'task_title', 'created_at']

    def validate(self, attrs):
        start_time = attrs.get('start_time')
        end_time = attrs.get('end_time')

        if start_time and end_time and start_time >= end_time:
            raise serializers.ValidationError({
                'end_time': "L'heure de fin doit être après l'heure de début."
            })
        return attrs

    def update(self, instance, validated_data):
        """Auto-update end_time when start_time changes (for drag & drop)."""
        from datetime import datetime, timedelta

        new_start_time = validated_data.get('start_time')
        new_end_time = validated_data.get('end_time')

        # If start_time is being changed but end_time is not provided
        if new_start_time and not new_end_time:
            # Calculate the original duration
            old_start = datetime.combine(datetime.today(), instance.start_time)
            old_end = datetime.combine(datetime.today(), instance.end_time)
            duration = old_end - old_start

            # If duration is invalid (negative or zero), use task's estimated duration
            if duration.total_seconds() <= 0:
                task_duration = instance.task.estimated_duration_minutes or 60
                duration = timedelta(minutes=task_duration)

            # Apply the duration to the new start time
            new_start = datetime.combine(datetime.today(), new_start_time)
            new_end = new_start + duration
            validated_data['end_time'] = new_end.time()

        return super().update(instance, validated_data)


class ConversationMessageSerializer(serializers.ModelSerializer):
    """Serializer for ConversationMessage model."""

    # Mesure interne du mode ombre LIRE (services/agent_v2/lecture.py,
    # CLES_METADONNEES): elle reste cote serveur, le client n'en a pas l'usage.
    METADONNEES_INTERNES = ('lecture', 'lecture_statut', 'lecture_fournisseur', 'lecture_ms')

    class Meta:
        model = ConversationMessage
        fields = ['id', 'role', 'content', 'attachment', 'metadata', 'created_at']
        read_only_fields = ['id', 'role', 'created_at']

    @classmethod
    def public_metadata(cls, message):
        meta = message.metadata
        if not isinstance(meta, dict):
            return {}
        hidden = set(cls.METADONNEES_INTERNES)
        if message.role == 'assistant' and meta.get('engine_version') != 'v3':
            # Preserve the transcript without rendering obsolete approval controls.
            hidden.update(('quick_replies', 'interactive_inputs', 'question_custom', 'question_posee'))
        return {key: value for key, value in meta.items() if key not in hidden}

    def to_representation(self, instance):
        data = super().to_representation(instance)
        data['metadata'] = self.public_metadata(instance)
        return data


class ChatInputSerializer(serializers.Serializer):
    """Serializer for chat input."""

    message = serializers.CharField(max_length=5000)


class ChatResponseSerializer(serializers.Serializer):
    """Serializer for chat response."""

    response = serializers.CharField()
    extracted_data = serializers.DictField(required=False)
    tasks_created = TaskSerializer(many=True, required=False)


class ScheduleGenerateSerializer(serializers.Serializer):
    """Serializer for schedule generation request."""

    start_date = serializers.DateField(required=False)
    force = serializers.BooleanField(default=False)


class ScheduleResponseSerializer(serializers.Serializer):
    """Serializer for schedule response."""

    recurring_blocks = RecurringBlockSerializer(many=True)
    scheduled_tasks = ScheduledBlockSerializer(many=True)
    unscheduled_tasks = TaskSerializer(many=True)


class OnboardingStatusSerializer(serializers.Serializer):
    """Serializer for onboarding status."""

    completed = serializers.BooleanField()
    current_step = serializers.IntegerField()
    total_steps = serializers.IntegerField()
    next_action = serializers.CharField()


class SharedScheduleSerializer(serializers.ModelSerializer):
    """Serializer for SharedSchedule model."""

    share_url = serializers.CharField(read_only=True)
    is_valid = serializers.SerializerMethodField()

    class Meta:
        model = SharedSchedule
        fields = [
            'id',
            'share_token',
            'title',
            'is_active',
            'expires_at',
            'include_tasks',
            'scope',
            'created_at',
            'view_count',
            'share_url',
            'is_valid',
        ]
        read_only_fields = ['id', 'share_token', 'created_at', 'view_count', 'share_url', 'is_valid']

    def get_is_valid(self, obj):
        return obj.is_valid()


class CreateShareSerializer(serializers.Serializer):
    """Serializer for creating a share link."""

    # Titre vide = la vue choisit le defaut selon la portee (« Mon planning »
    # ou « Ma journée »): un default fige ici masquerait la portee.
    title = serializers.CharField(max_length=100, required=False, allow_blank=True, default='')
    expires_in_days = serializers.IntegerField(required=False, min_value=1, max_value=365)
    include_tasks = serializers.BooleanField(default=False)
    scope = serializers.ChoiceField(choices=['week', 'today'], default='week')
