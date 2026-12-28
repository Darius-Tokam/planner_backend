"""Place selection is explicit. Never accept user-supplied provider identifiers without a scoped search."""

from datetime import date
from math import isfinite
from django.core import signing
from django.db import transaction
from django.utils import timezone
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from services import routing
from services.scheduling.journeys import for_date
from .models import UserPlace


class JourneyActions:
    @action(detail=False, methods=["post"], url_path="search")
    def search_places(self, request):
        q = request.data.get("query")
        if not isinstance(q, str) or not 3 <= len(q.strip()) <= 240:
            raise ValidationError("Précise le nom et la ville.")
        if not routing.enabled():
            return Response(
                {
                    "detail": "Recherche indisponible. Tu peux enregistrer ta position ou des coordonnées."
                },
                status=503,
            )
        return Response(
            [
                {
                    "label": r["label"],
                    "choice": signing.dumps(
                        [request.user.pk, r["id"]], salt="place-choice"
                    ),
                }
                for r in routing.candidates(q)
            ]
        )

    @action(detail=False, methods=["post"], url_path="confirm")
    def confirm_place(self, request):
        data = request.data
        if data.get("choice"):
            try:
                owner, key = signing.loads(
                    str(data["choice"]), salt="place-choice", max_age=900
                )
                if owner != request.user.pk:
                    raise signing.BadSignature
            except signing.BadSignature:
                raise ValidationError("Choix expiré. Relance la recherche.")
            values = routing.selected(key)
            if not values:
                raise ValidationError("Impossible de retrouver cette adresse.")
        elif data.get("latitude") is not None:
            values = self.point(data)
        else:
            raise ValidationError("Confirme un lieu avant de l’enregistrer.")
        with transaction.atomic():
            from django.contrib.auth import get_user_model

            get_user_model().objects.select_for_update().get(pk=request.user.pk)
            obj = None
            if data.get("id") is not None:
                from django.shortcuts import get_object_or_404

                if type(data["id"]) is not int:
                    raise ValidationError("Lieu invalide.")
                obj = get_object_or_404(self.get_queryset(), pk=data["id"])
            serializer = self.get_serializer(obj, data=data)
            serializer.is_valid(raise_exception=True)
            others = self.get_queryset().exclude(pk=getattr(obj, "pk", None))
            if others.filter(name__iexact=serializer.validated_data["name"]).exists():
                raise ValidationError("Ce nom est déjà utilisé.")
            if (
                serializer.validated_data.get("kind") == "home"
                and others.filter(kind="home", confirmed=True).exists()
            ):
                raise ValidationError("Modifie la maison existante.")
            serializer.save(user=request.user, **values)
        return Response(serializer.data)

    @staticmethod
    def point(data):
        try:
            lat, lon = float(data["latitude"]), float(data["longitude"])
            if (
                not isfinite(lat)
                or not isfinite(lon)
                or abs(lat) > 90
                or abs(lon) > 180
            ):
                raise ValueError
            return dict(latitude=lat, longitude=lon, confirmed=True)
        except (TypeError, ValueError, KeyError):
            raise ValidationError("Coordonnées invalides.")

    @action(detail=False, methods=["post"], url_path="journeys")
    def journeys(self, request):
        try:
            day = date.fromisoformat(request.data["date"])
            if abs((day - timezone.localdate()).days) > 730:
                raise ValueError
        except (KeyError, ValueError, TypeError):
            raise ValidationError("Jour invalide.")
        gps = None
        if "latitude" in request.data:
            if day != timezone.localdate():
                raise ValidationError(
                    "Position disponible pour aujourd’hui uniquement."
                )
            gps = UserPlace(
                name="Ma position", user=request.user, **self.point(request.data)
            )
        return Response(
            {"date": day.isoformat(), "journeys": for_date(request.user, day, gps)[1]},
            headers={"Cache-Control": "no-store"},
        )
