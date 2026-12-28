from django.urls import path

from . import views

urlpatterns = [
    path("connections/", views.overview),
    path("connections/start/", views.start),
    path("connections/<uuid:pk>/<slug:action>/", views.manage),
    path("oauth/<slug:provider>/", views.callback),
    path("oauth/retour/<slug:outcome>/", views.oauth_result),
    path("events/<slug:provider>/", views.events),
    path("proposals/", views.proposals),
    path("proposals/decision/", views.decision),
]
