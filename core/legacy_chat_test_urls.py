"""Exercise historical HTTP handlers in isolation, outside the shipped API."""
from django.urls import path
from planner.urls import urlpatterns as current
from .views import ChatView, ChatQuickRepliesView, ChatStreamView

urlpatterns = [
    path('api/chat/', ChatView.as_view()),
    path('api/chat/stream/', ChatStreamView.as_view()),
    path('api/chat/quick-replies/', ChatQuickRepliesView.as_view()),
    *current,
]
