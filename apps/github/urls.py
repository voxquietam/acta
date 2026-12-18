from django.urls import path

from .views import github_webhook

app_name = "github"

urlpatterns = [
    path("webhook/", github_webhook, name="webhook"),
]
