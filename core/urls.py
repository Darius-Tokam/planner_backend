"""
URL configuration for core app.
"""
from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .runtime_views import (RuntimeConfigView, RuntimeRunListView, RuntimeRunView,
                            RuntimeAnswerView, RuntimeStreamView, SingleMessageView,
                            RetiredStreamView, RetiredSuggestionsView)

from .views import (
    # Auth
    RegisterView,
    LoginView,
    PasswordResetRequestView,
    PasswordResetConfirmView,
    CheckEmailView,
    MeView,
    DeleteAccountView,
    McpTokenView, McpOAuthApproveView, McpOAuthLookupView, McpOAuthRedeemView,
    AppleAuthView,
    AnonymousAuthView,
    PushPublicKeyView,
    PushSubscribeView,
    PushUnsubscribeView,
    PushDeviceStatusView,
    PushTestView,
    PushSendView,
    AppareilPushEnregistrerView,
    AppareilPushRetirerView,
    TelemetrieAlarmesView,
    CalendarFeedView,
    CalendarICSView,
    WebhookEndpointView,
    WebhookEndpointDetailView,
    WebhookTestView,
    SocialConnectView,
    SocialConnectionsView,
    SocialAcceptView,
    SocialAvailabilityView,
    GoogleAuthView,
    # Profile
    ProfileView,
    AIConsentView,
    OnboardingStatusView,
    # Chat
    ChatUsageView,
    ChatTurnView,
    ChatDocumentView,
    ChatTranscriptionView,
    ConversationListView,
    ConversationDetailView,
    ConversationMessagesView,
    DailyBriefView,
    # ViewSets
    DocumentViewSet,
    UserPlaceViewSet,
    RecurringBlockViewSet,
    RecurringBlockCompletionViewSet,
    RecurringBlockExceptionViewSet,
    TaskViewSet,
    ReminderViewSet,
    RecurrenceSeriesViewSet,
    GoalViewSet,
    # Schedule
    ScheduleView,
    ScheduleGenerateView,
    ScheduleReplanView,
    ScheduleProposalApplyView,
    ScheduleUndoView,
    ScheduleRollOverView,
    ScheduleResetDayView,
    StreakView,
    WeeklySummaryView,
    ScheduledBlockView,
    # Conversation
    ConversationView,
    # AI Insights
    SuggestionsView,
    PatternsView,
    PredictDurationView,
    ConflictsView,
    SmartRescheduleView,
    NaturalLanguageScheduleView,
    # Share
    ShareScheduleView,
    ShareScheduleDetailView,
    PublicScheduleView,
    PublicPlanningByUsernameView,
    SchedulePlaceView,
)

router = DefaultRouter()
router.register(r'documents', DocumentViewSet, basename='document')
router.register(r'places', UserPlaceViewSet, basename='place')
router.register(r'recurring-blocks', RecurringBlockViewSet, basename='recurring-block')
router.register(r'recurring-completions', RecurringBlockCompletionViewSet, basename='recurring-completion')
router.register(r'recurring-exceptions', RecurringBlockExceptionViewSet, basename='recurring-exception')
router.register(r'tasks', TaskViewSet, basename='task')
router.register(r'reminders', ReminderViewSet, basename='reminder')
router.register(r'recurrence-series', RecurrenceSeriesViewSet, basename='recurrence-series')
router.register(r'goals', GoalViewSet, basename='goal')

urlpatterns = [
    path('mail/', include('courriels.urls')),
    # Auth endpoints
    path('schedule/place/', SchedulePlaceView.as_view(), name='schedule-place'),
    path('auth/register/', RegisterView.as_view(), name='register'),
    path('auth/login/', LoginView.as_view(), name='login'),
    path('auth/check-email/', CheckEmailView.as_view(), name='check-email'),
    path('auth/password-reset/', PasswordResetRequestView.as_view(), name='password-reset'),
    path('auth/password-reset/confirm/', PasswordResetConfirmView.as_view(), name='password-reset-confirm'),
    path('auth/google/', GoogleAuthView.as_view(), name='google-auth'),
    path('auth/apple/', AppleAuthView.as_view(), name='apple-auth'),
    path('auth/anonymous/', AnonymousAuthView.as_view(), name='anonymous-auth'),
    path('auth/me/', MeView.as_view(), name='me'),
    path('auth/delete-account/', DeleteAccountView.as_view(), name='delete-account'),
    path('auth/mcp-token/', McpTokenView.as_view(), name='mcp-token'),
    path('auth/mcp-oauth/approve/', McpOAuthApproveView.as_view(), name='mcp-oauth-approve'),
    path('auth/mcp-oauth/lookup/', McpOAuthLookupView.as_view(), name='mcp-oauth-lookup'),
    path('auth/mcp-oauth/redeem/', McpOAuthRedeemView.as_view(), name='mcp-oauth-redeem'),

    # Web Push (VAPID)
    path('push/vapid-key/', PushPublicKeyView.as_view(), name='push-vapid-key'),
    path('push/subscribe/', PushSubscribeView.as_view(), name='push-subscribe'),
    path('push/unsubscribe/', PushUnsubscribeView.as_view(), name='push-unsubscribe'),
    path('push/device-status/', PushDeviceStatusView.as_view(), name='push-device-status'),
    path('push/test/', PushTestView.as_view(), name='push-test'),
    path('push/send/', PushSendView.as_view(), name='push-send'),
    # Reveil silencieux iOS (APNs): l'app enregistre son token d'appareil
    path('push/appareil/', AppareilPushEnregistrerView.as_view(), name='push-appareil'),
    path('telemetrie/alarmes/', TelemetrieAlarmesView.as_view(), name='telemetrie-alarmes'),
    path('push/appareil/retirer/', AppareilPushRetirerView.as_view(), name='push-appareil-retirer'),

    # iCal calendar feed (subscribe from Google/Apple/Outlook)
    path('calendar/feed/', CalendarFeedView.as_view(), name='calendar-feed'),
    path('calendar/<uuid:token>.ics', CalendarICSView.as_view(), name='calendar-ics'),

    # Social co-presence
    path('social/connect/', SocialConnectView.as_view(), name='social-connect'),
    path('social/connections/', SocialConnectionsView.as_view(), name='social-connections'),
    path('social/connections/<int:connection_id>/accept/', SocialAcceptView.as_view(), name='social-accept'),
    path('social/availability/', SocialAvailabilityView.as_view(), name='social-availability'),

    # Outbound webhooks (n8n / automation)
    path('webhooks/', WebhookEndpointView.as_view(), name='webhooks'),
    path('webhooks/test/', WebhookTestView.as_view(), name='webhooks-test'),
    path('webhooks/<int:hook_id>/', WebhookEndpointDetailView.as_view(), name='webhooks-detail'),

    # Profile endpoints
    path('profile/', ProfileView.as_view(), name='profile'),
    path('ai/consent/', AIConsentView.as_view(), name='ai-consent'),
    path('profile/onboarding-status/', OnboardingStatusView.as_view(), name='onboarding-status'),

    # Chat endpoint
    path('chat/', SingleMessageView.as_view(), name='chat'),
    path('chat/runtime/', RuntimeConfigView.as_view(), name='chat-runtime'),
    path('chat/runs/', RuntimeRunListView.as_view(), name='runtime-runs'),
    path('chat/runs/<uuid:run_id>/', RuntimeRunView.as_view(), name='runtime-run'),
    path('chat/runs/<uuid:run_id>/events/', RuntimeStreamView.as_view(), name='runtime-events'),
    path('chat/interactions/<uuid:interaction_id>/answer/', RuntimeAnswerView.as_view(), name='runtime-answer'),
    path('chat/usage/', ChatUsageView.as_view(), name='chat-usage'),
    path('chat/turns/<uuid:turn_id>/', ChatTurnView.as_view(), name='chat-turn'),
    path('chat/quick-replies/', RetiredSuggestionsView.as_view(), name='chat-quick-replies'),
    path('chat/stream/', RetiredStreamView.as_view(), name='chat-stream'),
    path('chat/documents/<int:pk>/', ChatDocumentView.as_view(), name='chat-document'),
    path('chat/documents/<int:pk>/file/', ChatDocumentView.as_view(), {'original': True}, name='chat-document-file'),
    path('chat/transcrire/', ChatTranscriptionView.as_view(), name='chat-transcrire'),
    # Conversations (style OpenCode : un fil d'historique par conversation)
    path('conversations/', ConversationListView.as_view(), name='conversations'),
    path('conversations/<int:pk>/', ConversationDetailView.as_view(), name='conversation-detail'),
    path('conversations/<int:pk>/messages/', ConversationMessagesView.as_view(), name='conversation-messages'),

    # Schedule endpoints
    path('schedule/', ScheduleView.as_view(), name='schedule'),
    path('schedule/generate/', ScheduleGenerateView.as_view(), name='schedule-generate'),
    path('schedule/replan/', ScheduleReplanView.as_view(), name='schedule-replan'),
    path('schedule/proposal/apply/', ScheduleProposalApplyView.as_view(), name='schedule-proposal-apply'),
    path('schedule/undo/', ScheduleUndoView.as_view(), name='schedule-undo'),
    path('schedule/rollover/', ScheduleRollOverView.as_view(), name='schedule-rollover'),
    path('schedule/reset-day/', ScheduleResetDayView.as_view(), name='schedule-reset-day'),
    path('schedule/<int:block_id>/', ScheduledBlockView.as_view(), name='schedule-block'),

    # Ancienne route historique (messages globaux) : supprimee, le systeme de
    # conversations (ci-dessus) la remplace. Gardée en commentaire pour mémoire.
    # path('conversations/', ConversationView.as_view(), name='conversations'),

    # AI Insights endpoints
    path('insights/daily-brief/', DailyBriefView.as_view(), name='daily-brief'),
    path('insights/suggestions/', SuggestionsView.as_view(), name='suggestions'),
    path('insights/patterns/', PatternsView.as_view(), name='patterns'),
    path('insights/predict-duration/', PredictDurationView.as_view(), name='predict-duration'),
    path('insights/conflicts/', ConflictsView.as_view(), name='conflicts'),
    path('insights/smart-reschedule/', SmartRescheduleView.as_view(), name='smart-reschedule'),
    path('insights/natural-language/', NaturalLanguageScheduleView.as_view(), name='natural-language'),
    path('insights/streak/', StreakView.as_view(), name='streak'),
    path('insights/weekly-summary/', WeeklySummaryView.as_view(), name='weekly-summary'),

    # Share endpoints
    path('schedule/share/', ShareScheduleView.as_view(), name='share-schedule'),
    path('schedule/share/<int:share_id>/', ShareScheduleDetailView.as_view(), name='share-schedule-detail'),
    path('shared/<uuid:share_token>/', PublicScheduleView.as_view(), name='public-schedule'),
    path('planning/<str:username>/', PublicPlanningByUsernameView.as_view(), name='public-planning'),

    # Router URLs (documents, recurring-blocks, tasks)
    path('', include(router.urls)),
]
