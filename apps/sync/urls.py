from django.urls import path

from .views import SyncTokenView, jwks_view

urlpatterns = [
    path(
        "sync/token/",
        SyncTokenView.as_view(),
        name="sync-token",
    ),
    path(
        "sync/jwks.json",
        jwks_view,
        name="sync-jwks",
    ),
]
