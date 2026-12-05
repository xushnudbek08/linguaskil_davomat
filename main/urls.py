from django.urls import path

from main.extension_sync import extension_sync_view
from . import views

urlpatterns = [
    # Kirish va ro'yxatdan o'tish
    path("login/", views.login_view, name="login"),
    path("register/", views.register_view, name="register"),
    path("logout/", views.logout_view, name="logout"),

    # Asosiy sahifalar
    path("", views.dashboard, name="dashboard"),
    path("fanlar/", views.fanlar_view, name="fanlar"),
    path("davomat/", views.davomat_view, name="davomat"),
    path("oyni-yopish/", views.oyni_yopish_view, name="oyni_yopish"),
    path("integration/", views.integration_view, name="integration"),

    # Sinxronizatsiya va Chrome Extension API
    path("sync/", views.sync_action, name="sync"),
    path("api/pair/connect/", views.pair_connect, name="pair_connect"),
    path("api/extension-sync/", extension_sync_view),
]