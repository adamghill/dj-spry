from django.contrib import admin
from django.urls import include, path
from ninja import NinjaAPI
from shop import views

api = NinjaAPI()


@api.get("/ping")
def ping(request):
    return {"pong": True}


urlpatterns = [
    path("__reload__/", include("django_browser_reload.urls")),
    path("admin/", admin.site.urls),
    path("api/", api.urls),
    path("", views.message),
    path("pid/", views.pid),
    path("argv/", views.argv),
    path("slow/", views.slow),
    path("page/", views.page),
    path("greeting/", views.greeting),
    path("drf/", views.drf),
]
